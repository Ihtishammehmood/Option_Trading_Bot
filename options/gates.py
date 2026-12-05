"""The mandatory hard gates of the strategy file. A high score can never override a failed gate.

Contract gates (per option contract): fresh data (chain age), executable market, contract liquidity, spread, contract
fit (type, DTE, delta, theta), plus a consistency check of ThetaData's underlying price against IBKR.
Candidate gates (per signal): fresh data (underlying age), event risk, measurable invalidation, deduplication.

`clear_direction` was removed on 2026-11-07 (Phase 2, 2.2). It compared `dres.direction` with the direction
derived FROM `dres` one line earlier (pipeline.py:368), so it could not fail by construction: a tautology, not
a filter, and it rejected 0 of 90,123 candidates in the month. Recoverable with `git revert`.

`measurable_invalidation` was proposed for removal in the same item and is DELIBERATELY KEPT - see the
docstring on `invalidation` below. Phase 1's "0 blocks" figure was true of the current configuration only; over
the full month the gate rejected 753 candidates and was the sole reason on 458.
A spread between spread_max and spread_reject passes as SOFT: the candidate can be WATCH only and takes the spread
penalty. Every result carries its reason and is stored."""

import logging
import time
from dataclasses import dataclass

from core.market_calendar import CLOCK
from options.chain import age_s, mid, spread_pct

logger = logging.getLogger("gates")


@dataclass
class GateResult:
    name: str
    ok: bool
    soft: bool
    note: str


class HardGates:
    def __init__(self, cfg, store, events):
        self.store = store
        self.events = events
        self.max_und_age = cfg.float("gates", "max_underlying_age_s")
        self.max_chain_age = cfg.float("gates", "max_chain_age_s")
        self.min_oi = cfg.float("gates", "min_open_interest")
        self.min_vol = cfg.float("gates", "min_volume")
        self.spread_ok = cfg.float("gates", "spread_max")
        self.spread_reject = cfg.float("gates", "spread_reject")
        self.dedup_min = cfg.float("gates", "dedup_minutes")
        self.dedup_improve = cfg.float("gates", "dedup_score_improvement")
        self.z_spread = cfg.float("gates", "zero_dte_spread_max")
        self.z_oi = cfg.float("gates", "zero_dte_min_open_interest")
        self.z_vol = cfg.float("gates", "zero_dte_min_volume")
        self.max_premium = cfg.float("gates", "max_premium")
        self.max_gap = cfg.float("chain", "max_underlying_gap_pct") / 100.0
        self.max_theta = {}
        for item in cfg.list("selection", "max_theta_pct"):
            name, value = item.split(":")
            self.max_theta[name.strip()] = float(value)
        # contract volume minimum by time of day (Bader v2.6.1 p.12-13, gate G04): (minutes after 09:30, fraction)
        self.vol_floor = cfg.float("gates", "min_volume_floor")
        self.vol_curve = []
        for item in cfg.list("gates", "volume_curve"):
            clock, value = item.split("=")
            hh, mm = clock.strip().split(":")
            self.vol_curve.append((int(hh) * 60 + int(mm) - 570, float(value)))
        if any(b[0] <= a[0] or b[1] < a[1] for a, b in zip(self.vol_curve, self.vol_curve[1:])) or \
                any(m <= 0 or not 0.0 <= f <= 1.0 for m, f in self.vol_curve):
            raise ValueError("[gates] volume_curve must be increasing times after 09:30 with fractions from 0 to 1")

    def volume_fraction(self, now):
        """Share of a usual day's contract volume traded by `now` (New York), straight lines between the curve points
        from 09:30 = 0; the last point's fraction after it."""
        t = now.hour * 60 + now.minute + now.second / 60.0 - 570
        prev_m, prev_f = 0.0, 0.0
        if t <= 0:
            return 0.0
        for m, f in self.vol_curve:
            if t <= m:
                return prev_f + (f - prev_f) * (t - prev_m) / (m - prev_m)
            prev_m, prev_f = m, f
        return prev_f

    def required_volume(self, trade_type, now=None):
        """Contract volume minimum now: the full-day minimum times the share of the day done, never under the floor.
        An empty volume_curve keeps the full-day minimum all session."""
        base = self.z_vol if trade_type == "zero_dte" else self.min_vol
        if not self.vol_curve:
            return base
        return max(min(self.vol_floor, base), base * self.volume_fraction(now or CLOCK.now()))

    # ------------------------------------------------------------------------------------------------ contract
    def contract(self, row, direction, trade_type, band, ib_price):
        """All contract gates. Returns (passed, soft, results)."""
        results = []
        zero_dte = trade_type == "zero_dte"
        age = age_s(row.get("quote_ts"))
        results.append(GateResult("fresh_chain", age is not None and age <= self.max_chain_age, False,
                                  "chain age %s s" % ("%.0f" % age if age is not None else "n/a")))
        bid, ask = row.get("bid"), row.get("ask")
        executable = bid is not None and ask is not None and bid > 0 and ask > bid and mid(row)
        results.append(GateResult("executable", bool(executable), False, "bid %s ask %s" % (bid, ask)))
        min_oi = self.z_oi if zero_dte else self.min_oi
        min_vol = self.required_volume(trade_type)
        oi, vol = row.get("open_interest") or 0, row.get("volume") or 0
        results.append(GateResult("liquidity", oi >= min_oi and vol >= min_vol, False,
                                  "OI %d vol %d (min %d/%d)" % (oi, vol, min_oi, min_vol)))
        sp = spread_pct(row)
        if sp is None:
            results.append(GateResult("spread", False, False, "no spread"))
        else:
            limit_ok = self.z_spread if zero_dte else self.spread_ok
            if sp <= limit_ok:
                results.append(GateResult("spread", True, False, "spread %.1f%%" % (sp * 100)))
            elif not zero_dte and sp <= self.spread_reject:
                results.append(GateResult("spread", True, True, "spread %.1f%% (soft zone)" % (sp * 100)))
            else:
                results.append(GateResult("spread", False, False, "spread %.1f%%" % (sp * 100)))
        if self.max_premium > 0:
            results.append(GateResult("max_premium", ask is not None and ask <= self.max_premium, False,
                                      "ask %s (max %.2f)" % (ask, self.max_premium)))
        right_ok = row.get("right") == ("C" if direction == "CALL" else "P")
        delta = row.get("delta")
        min_dte, max_dte, dmin, dmax = band
        fit_notes = []
        fit = right_ok
        if not right_ok:
            fit_notes.append("wrong right")
        if not (min_dte <= row.get("dte", -1) <= max_dte):
            fit = False
            fit_notes.append("DTE %s" % row.get("dte"))
        if delta is None or not (dmin <= abs(delta) <= dmax):
            fit = False
            fit_notes.append("delta %s" % (("%.2f" % delta) if delta is not None else "n/a"))
        if (direction == "CALL" and delta is not None and delta < 0) or (direction == "PUT" and delta is not None and
                                                                         delta > 0):
            fit = False
            fit_notes.append("delta sign")
        m = mid(row)
        theta = row.get("theta")
        theta_limit = self.max_theta.get(trade_type, 1.0)
        # a limit of 0 means no theta check (0DTE: a same-day contract loses its whole time value within the day)
        if m and theta is not None and theta_limit > 0:
            theta_pct = abs(theta) / m
            if theta_pct > theta_limit:
                fit = False
                fit_notes.append("theta %.1f%%/day" % (theta_pct * 100))
        if row.get("iv") is None or row.get("iv") <= 0:
            fit = False
            fit_notes.append("IV missing")
        results.append(GateResult("contract_fit", fit, False, ", ".join(fit_notes) or "%s fits" % trade_type))
        und = row.get("underlying")
        if und and ib_price:
            gap = abs(und - ib_price) / ib_price
            results.append(GateResult("underlying_check", gap <= self.max_gap, False,
                                      "Theta %.2f vs IBKR %.2f" % (und, ib_price)))
        passed = all(r.ok for r in results)
        soft = any(r.soft for r in results)
        return passed, soft, results

    # ------------------------------------------------------------------------------------------------ candidate
    def fresh_underlying(self, age):
        return GateResult("fresh_underlying", age is not None and age <= self.max_und_age, False,
                          "underlying age %s s" % ("%.1f" % age if age is not None else "n/a"))

    @staticmethod
    def invalidation(plan):
        """KEPT, against the Phase 1 recommendation, on the evidence in review/phase2/replay_2_2.py.

        It rejects nothing in the current configuration - 0 of 68,005 evaluations since 19 October - but it is
        not dead code: across the whole of October it rejected **753** candidates, and on **458** of them it
        was the ONLY gate rejecting, so without it those 458 would not have been AVOID. The last one fired on
        16 October, the day the current configuration landed. A guard with nothing to catch today and a
        demonstrated history of catching things is worth one function call.
        """
        ok = plan is not None and plan.get("invalidation") and plan.get("r") and plan["r"] > 0 and \
            plan.get("valid_until")
        return GateResult("measurable_invalidation", bool(ok), False,
                          "invalidation %.2f, R %.2f" % (plan["invalidation"], plan["r"]) if ok else "no invalidation")

    def event_risk(self, symbol, trade_type, now, expiry=None):
        reason = self.events.blocking_reason(symbol, trade_type, now, expiry)
        return GateResult("event_risk", reason is None, False, reason or "no event in the holding window")

    def open_signal(self, contract_key):
        """Id of the open (sent or active) entry signal on this contract, or None."""
        rows = self.store.query("SELECT id FROM signals WHERE kind='ENTRY' AND state IN ('SENT', 'ACTIVE') AND "
                                "contract_key=?", (contract_key,))
        return rows[0]["id"] if rows else None

    def dedup(self, symbol, direction, engine, score, level, contract_key):
        # never two open signals on the same contract; other contracts of the same symbol stay open to new signals
        # (Ayman, Oct 16), within the file's 30-minute rule below
        open_id = self.open_signal(contract_key)
        if open_id:
            return GateResult("dedup", False, False, "open signal %s on the same contract" % open_id)
        since = int(time.time() - self.dedup_min * 60)
        # EVERY alert in the window has to be cleared, not only the most recent one. Comparing against a single
        # LIMIT 1 row let chains of alerts minutes apart through: alert B could beat A on score, and C could then
        # beat B while being an exact repeat of A, which is how 61 duplicates were sent in October (Phase 1
        # defect 1). A new alert is a repeat unless it improves the score, or moves the level, against all of them.
        rows = self.store.query("SELECT score, level FROM signals WHERE symbol=? AND direction=? AND engine=? AND "
                                "created_ts>=? ORDER BY created_ts DESC", (symbol, direction, engine, since))
        if not rows:
            return GateResult("dedup", True, False, "no recent alert")
        for prev in rows:
            improved = score >= (prev["score"] or 0) + self.dedup_improve
            new_level = prev["level"] and level and abs(level - prev["level"]) / prev["level"] > 0.002
            if not (improved or bool(new_level)):
                return GateResult("dedup", False, False,
                                  "repeat of 1 of %d alerts in the last %d min (score %.0f level %.2f)"
                                  % (len(rows), self.dedup_min, prev["score"] or 0, prev["level"] or 0))
        return GateResult("dedup", True, False,
                          "clears all %d alerts in the last %d min" % (len(rows), self.dedup_min))
