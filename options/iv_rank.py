"""IV Rank from ThetaData's daily implied volatility history.

IV30: the 30-day constant-maturity at-the-money implied volatility, interpolated between the expirations around 30
days. ATM IV of an expiration is the mean IV of the call and the put at the strike nearest the underlying.
History: /option/history/greeks/eod with expiration=* (one day per request, as the API requires), max_dte and a
small strike_range. IV Rank = (current IV30 - lowest) / (highest - lowest) over the last 252 sessions.
The backfill runs outside regular hours only (configurable), and afterwards one new day is appended each day."""

import asyncio
import logging
import time
from datetime import date

from core.market_calendar import CLOCK
from core.theta_client import normalize_expiration, right_letter, to_float

logger = logging.getLogger("iv_rank")


def _exp_date(text):
    text = normalize_expiration(text)
    return date(int(text[0:4]), int(text[4:6]), int(text[6:8]))


def iv30(rows, day, target_dte, min_dte, max_dte, underlying=None, min_iv=0.02):
    """rows: dicts with expiration, strike, right, iv (or implied_vol), underlying (or underlying_price).
    IVs below min_iv are treated as bad data (seen on SPXW end-of-day Greeks of early-close sessions)."""
    by_exp = {}
    und = underlying
    for row in rows:
        iv = row.get("iv") if "iv" in row else to_float(row.get("implied_vol"))
        if iv is None or iv < min_iv or iv > 5:
            continue
        exp = normalize_expiration(row.get("expiration"))
        dte = (_exp_date(exp) - day).days
        if dte < min_dte or dte > max_dte:
            continue
        u = row.get("underlying") if "underlying" in row else to_float(row.get("underlying_price"))
        if und is None and u:
            und = u
        by_exp.setdefault(exp, []).append((float(row["strike"]), right_letter(row.get("right")), iv, u or und))
    points = []
    for exp, items in by_exp.items():
        ref = und or next((x[3] for x in items if x[3]), None)
        if not ref:
            continue
        nearest = min(items, key=lambda x: abs(x[0] - ref))[0]
        ivs = [x[2] for x in items if x[0] == nearest]
        if ivs:
            points.append(((_exp_date(exp) - day).days, sum(ivs) / len(ivs)))
    if not points:
        return None, 0
    points.sort()
    below = [p for p in points if p[0] <= target_dte]
    above = [p for p in points if p[0] >= target_dte]
    if below and above:
        (d1, v1), (d2, v2) = below[-1], above[0]
        value = v1 if d1 == d2 else v1 + (v2 - v1) * (target_dte - d1) / float(d2 - d1)
    else:
        value = min(points, key=lambda p: abs(p[0] - target_dte))[1]
    return value, len(points)


class IVRank:
    def __init__(self, cfg, theta, store, calendar, universe):
        self.theta = theta
        self.store = store
        self.calendar = calendar
        self.universe = universe
        self.lookback = cfg.int("iv_rank", "lookback_days")
        self.min_history = cfg.int("iv_rank", "min_history_days")
        self.target = cfg.int("iv_rank", "target_dte")
        self.min_dte = cfg.int("iv_rank", "min_dte")
        self.max_dte = cfg.int("iv_rank", "max_dte")
        self.strike_range = cfg.int("iv_rank", "backfill_strike_range")
        self.outside_rth_only = cfg.bool("iv_rank", "backfill_outside_rth_only")
        self.min_iv = cfg.float("iv_rank", "min_valid_iv")
        self.running = False

    def history(self, symbol):
        rows = self.store.query("SELECT day, iv30 FROM iv_history WHERE symbol=? AND iv30 IS NOT NULL ORDER BY day DESC "
                                "LIMIT ?", (symbol, self.lookback))
        return [r["iv30"] for r in rows]

    def rank(self, symbol, current):
        values = self.history(symbol)
        if current is None or len(values) < self.min_history:
            return None
        low, high = min(values + [current]), max(values + [current])
        if high <= low:
            return None
        return 100.0 * (current - low) / (high - low)

    def current(self, chain_rows):
        today = CLOCK.now().date()
        value, _n = iv30(list(chain_rows), today, self.target, self.min_dte, self.max_dte, min_iv=self.min_iv)
        return value

    def missing_days(self, symbol):
        today = CLOCK.now().date()
        days = self.calendar.previous_sessions(today, self.lookback)
        done = {r["day"] for r in self.store.query("SELECT day FROM iv_backfill_done WHERE symbol=?", (symbol,))}
        return [d for d in days if d.isoformat() not in done]

    async def _one(self, symbol, root, day):
        params = {"symbol": root, "expiration": "*", "start_date": day.strftime("%Y%m%d"),
                  "end_date": day.strftime("%Y%m%d"), "max_dte": self.max_dte + 5, "strike_range": self.strike_range}
        result = await self.theta.history("/option/history/greeks/eod", params, eod=True)
        if result.ok:
            value, n = iv30(result.rows, day, self.target, self.min_dte, self.max_dte, min_iv=self.min_iv)
            self.store.execute("INSERT OR REPLACE INTO iv_history (symbol, day, iv30, n_points) VALUES (?, ?, ?, ?)",
                               (symbol, day.isoformat(), value, n))
            status = "ok" if value is not None else "no_points"
        elif result.no_data:
            status = "no_data"
        else:
            return False
        self.store.execute("INSERT OR REPLACE INTO iv_backfill_done (symbol, day, status) VALUES (?, ?, ?)",
                           (symbol, day.isoformat(), status))
        return True

    async def backfill(self, force=False):
        """Fill every missing day for every symbol with options. Skipped during regular hours unless forced."""
        if self.running:
            return
        if self.outside_rth_only and self.calendar.is_open() and not force:
            logger.info("IV history backfill postponed until after the close")
            return
        self.running = True
        t0 = time.perf_counter()
        total = 0
        try:
            for info in self.universe.all():
                if not info.option_roots:
                    continue
                days = self.missing_days(info.symbol)
                if not days:
                    continue
                root = info.option_roots[0]
                logger.info("IV history backfill %s (%s): %d days", info.symbol, root, len(days))
                for start in range(0, len(days), 16):
                    batch = days[start:start + 16]
                    results = await asyncio.gather(*(self._one(info.symbol, root, d) for d in batch))
                    total += sum(1 for r in results if r)
                    if self.outside_rth_only and self.calendar.is_open() and not force:
                        logger.info("Market opened: IV backfill paused (%d days done)", total)
                        return
        finally:
            self.running = False
        logger.info("IV history backfill done: %d symbol-days in %.0f s", total, time.perf_counter() - t0)

    def coverage(self):
        rows = self.store.query("SELECT symbol, COUNT(*) AS n FROM iv_history WHERE iv30 IS NOT NULL GROUP BY symbol")
        return {r["symbol"]: r["n"] for r in rows}
