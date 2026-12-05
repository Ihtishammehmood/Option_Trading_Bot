"""Score v2, in shadow (Phase 2): is the move the strategy needs bigger than the move it has to pay for?

Phase 1 established that the live score does not predict outcomes. Score v2 asks a different question, the
one an option buyer actually faces:

    edge ratio = expected move of the underlying over the holding time
                 -------------------------------------------------------
                 move needed just to break even on the contract

Both sides are in underlying points, so the ratio is dimensionless and a value below 1 means the trade needs a
bigger move than the symbol typically makes in the time it is held - before being right about direction at all.

  expected move  = sigma_day * sqrt(holding days) * price, with sigma_day the standard deviation of daily log
                   returns from `bot/config/expected_move.json`. A same-day contract uses the fraction of the
                   session that is left rather than a whole day.
  break-even     = (round-trip spread + theta over the hold) / |delta|. The spread is ask - bid, which is one
                   full round trip and the same accounting the whole review uses (buy the ask, sell the bid).
                   Theta is per day and is charged for the holding time. Dividing by delta converts a premium
                   cost into the underlying move that recovers it.
  IV / RV20      = the contract's implied volatility over the symbol's 20-session realised volatility,
                   annualised in the table so the two are on the same footing. Above 1 is paying up for
                   volatility; the cut-off is a declared 1.3.

THIS CHANGES NOTHING VISIBLE. It is computed for every candidate and written to that candidate's `reasons`,
and no decision reads it. The cut-offs are declared in config so that when there are enough shadow rows to
judge, the comparison is against a number fixed in advance rather than one chosen afterwards.

A symbol missing from the table yields no verdict rather than a guess - NDX has no history in this repository,
so it will log `score_v2: no table` until a table covering it exists.
"""

import json
import logging
import math
import os

logger = logging.getLogger("score_v2")

TRADING_MINUTES = 390.0


class ScoreV2:
    def __init__(self, cfg, base_dir=None):
        self.enabled = cfg.bool("score_v2", "enabled")
        self.min_ratio = cfg.float("score_v2", "min_edge_ratio")
        self.max_iv_rv = cfg.float("score_v2", "max_iv_rv")
        self.include_theta = cfg.bool("score_v2", "include_theta")
        self.hold_days = {}
        for item in cfg.list("trade_types", "hold_days"):
            name, _, value = item.partition(":")
            try:
                self.hold_days[name.strip()] = float(value)
            except ValueError:
                continue
        rel = cfg.str("score_v2", "table")
        base = base_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.path = rel if os.path.isabs(rel) else os.path.join(base, rel)
        self.table, self.meta = {}, {}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.table = data.get("symbols") or {}
            self.meta = data.get("_meta") or {}
            logger.info("Score v2 table: %d symbols, built %s", len(self.table), self.meta.get("built", "?"))
        except (OSError, ValueError) as exc:
            # a missing table must not stop the bot: shadow scoring simply reports nothing
            logger.error("Score v2 table unreadable at %s: %s", self.path, exc)
            self.table, self.meta = {}, {}

    # ------------------------------------------------------------------------------------ the two sides
    def hold_fraction(self, trade_type, minutes_to_close=None):
        """Holding time in trading days. A same-day contract holds what is left of the session, not a day."""
        days = self.hold_days.get(trade_type)
        if days is None:
            days = 1.0
        if days > 0:
            return days
        left = TRADING_MINUTES if minutes_to_close is None else max(5.0, float(minutes_to_close))
        return min(1.0, left / TRADING_MINUTES)

    def expected_move(self, symbol, trade_type, price, minutes_to_close=None):
        """Points the underlying typically travels over the holding time. None when the symbol has no table."""
        t = self.table.get(symbol)
        if not t or not price:
            return None
        sigma = t.get("sigma_day")
        if not sigma:
            return None
        return float(sigma) * math.sqrt(self.hold_fraction(trade_type, minutes_to_close)) * float(price)

    def break_even_move(self, row, trade_type, minutes_to_close=None):
        """Underlying points needed to recover the round-trip spread (and theta over the hold)."""
        bid, ask, delta = row.get("bid"), row.get("ask"), row.get("delta")
        if not bid or not ask or not delta:
            return None
        cost = float(ask) - float(bid)
        if cost < 0:
            return None
        if self.include_theta:
            theta = abs(float(row.get("theta") or 0.0))
            cost += theta * self.hold_fraction(trade_type, minutes_to_close)
        d = abs(float(delta))
        if d < 1e-6:
            return None
        return cost / d

    def iv_rv(self, symbol, row):
        """Implied over realised (both annualised). None when either side is missing."""
        t = self.table.get(symbol)
        iv = row.get("iv")
        if not t or not iv:
            return None
        rv = t.get("rv20")
        if not rv:
            return None
        return float(iv) / float(rv)

    # ------------------------------------------------------------------------------------- the verdict
    def assess(self, symbol, row, trade_type, price, regime_label=None, minutes_to_close=None):
        """{ratio, expected, break_even, iv_rv, regime, verdict, note} - or None when switched off."""
        if not self.enabled:
            return None
        if symbol not in self.table:
            return {"ratio": None, "expected": None, "break_even": None, "iv_rv": None,
                    "regime": regime_label, "verdict": "no_table",
                    "note": "score_v2: no table for %s" % symbol}
        exp = self.expected_move(symbol, trade_type, price, minutes_to_close)
        be = self.break_even_move(row, trade_type, minutes_to_close)
        ivrv = self.iv_rv(symbol, row)
        ratio = (exp / be) if (exp is not None and be) else None
        if ratio is None:
            return {"ratio": None, "expected": exp, "break_even": be, "iv_rv": ivrv,
                    "regime": regime_label, "verdict": "incomplete",
                    "note": "score_v2: incomplete (expected %s, break-even %s)"
                            % ("n/a" if exp is None else "%.3f" % exp,
                               "n/a" if be is None else "%.3f" % be)}
        ok_ratio = ratio > self.min_ratio
        ok_iv = ivrv is None or ivrv < self.max_iv_rv
        verdict = "pass" if (ok_ratio and ok_iv) else "fail"
        note = ("score_v2: ratio %.2f (need >%.2f), iv/rv %s (need <%.2f), regime %s -> %s"
                % (ratio, self.min_ratio,
                   "n/a" if ivrv is None else "%.2f" % ivrv, self.max_iv_rv,
                   regime_label or "n/a", verdict))
        return {"ratio": ratio, "expected": exp, "break_even": be, "iv_rv": ivrv,
                "regime": regime_label, "verdict": verdict, "note": note}
