"""Option chain snapshots from ThetaData (adapted from data_research/test_03 spec_snapshot_chains).

One chain = three snapshots with expiration=* (first-order Greeks with bid/ask/IV/underlying price, day OHLC with
volume, open interest), merged by contract. Only requested for symbols that have a setup.
The OHLC snapshot keeps each contract's last traded day (and lists expired expirations), so only rows stamped today
count as volume and expirations before today are dropped."""

import asyncio
import logging
from datetime import date, datetime

from core.market_calendar import CLOCK
from core.theta_client import contract_key, normalize_expiration, parse_et_timestamp, right_letter, to_float

logger = logging.getLogger("chain")

ENDPOINTS = ("/option/snapshot/greeks/first_order", "/option/snapshot/ohlc", "/option/snapshot/open_interest")


def exp_date(expiration):
    text = normalize_expiration(expiration)
    return date(int(text[0:4]), int(text[4:6]), int(text[6:8]))


class ChainFetcher:
    def __init__(self, cfg, theta):
        self.theta = theta
        self.strike_range = cfg.int("chain", "strike_range")

    async def fetch(self, root, max_dte):
        params = {"symbol": root, "expiration": "*", "max_dte": int(max_dte), "strike_range": self.strike_range}
        results = await asyncio.gather(*(self.theta.snapshot(ep, params) for ep in ENDPOINTS))
        greeks, ohlc, oi = results
        chain = {}
        # without volume or open interest the liquidity gate would reject every contract for the wrong reason
        if not (greeks.ok and ohlc.ok and oi.ok):
            return chain, results
        today = CLOCK.now().date()
        for row in greeks.rows:
            try:
                key = contract_key(root, row["expiration"], row["strike"], row["right"])
            except (KeyError, TypeError, ValueError):
                continue
            expiration = normalize_expiration(row["expiration"])
            if exp_date(expiration) < today:
                continue
            chain[key] = {
                "key": key, "root": root, "expiration": expiration, "strike": float(row["strike"]),
                "right": right_letter(row["right"]), "dte": (exp_date(expiration) - today).days,
                "bid": to_float(row.get("bid")), "ask": to_float(row.get("ask")),
                "delta": to_float(row.get("delta")), "theta": to_float(row.get("theta")),
                "vega": to_float(row.get("vega")), "iv": to_float(row.get("implied_vol")),
                "iv_error": to_float(row.get("iv_error")), "underlying": to_float(row.get("underlying_price")),
                "quote_ts": parse_et_timestamp(row.get("timestamp")),
                "underlying_ts": parse_et_timestamp(row.get("underlying_timestamp")),
                "volume": 0.0, "open_interest": 0.0,
            }
        for rows, field, target in ((ohlc.rows if ohlc.ok else [], "volume", "volume"),
                                    (oi.rows if oi.ok else [], "open_interest", "open_interest")):
            for row in rows:
                try:
                    key = contract_key(root, row["expiration"], row["strike"], row["right"])
                except (KeyError, TypeError, ValueError):
                    continue
                if key not in chain:
                    continue
                if target == "volume":
                    stamp = parse_et_timestamp(row.get("timestamp"))
                    if stamp is None or stamp.date() != today:
                        continue
                chain[key][target] = to_float(row.get(field)) or 0.0
        return chain, results

    async def quote(self, root, expiration, strike, right):
        """Fresh first-order Greeks snapshot of one contract (bid, ask, delta, IV, timestamps)."""
        params = {"symbol": root, "expiration": normalize_expiration(expiration), "strike": "%.3f" % float(strike),
                  "right": "call" if right_letter(right) == "C" else "put"}
        result = await self.theta.snapshot("/option/snapshot/greeks/first_order", params)
        if not result.ok or not result.rows:
            return None
        row = result.rows[0]
        return {"bid": to_float(row.get("bid")), "ask": to_float(row.get("ask")), "delta": to_float(row.get("delta")),
                "iv": to_float(row.get("implied_vol")), "underlying": to_float(row.get("underlying_price")),
                "quote_ts": parse_et_timestamp(row.get("timestamp"))}


def mid(row):
    bid, ask = row.get("bid"), row.get("ask")
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return None
    return (bid + ask) / 2.0


def spread_pct(row):
    m = mid(row)
    if not m:
        return None
    return (row["ask"] - row["bid"]) / m


def age_s(stamp):
    if stamp is None:
        return None
    return (CLOCK.now() - stamp).total_seconds()
