"""Risk plan of a signal: trigger, invalidation on the underlying (setup level plus an ATR buffer, never an option
percentage), R, targets at 1R and 2R (or the next price level), validity and time stop per trade type, and the
maximum contract entry price shown in the alert. Also the cap on simultaneous alerts per sector and direction.
The stop and targets are then priced as contract prices (Bader, call 9): same levels, shown and tracked on the
contract."""

import logging
import math
from datetime import datetime, timedelta

from analysis.indicators import last
from settings import ET

logger = logging.getLogger("risk")


def _cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _black_scholes(spot, strike, years, vol, rate, right):
    """European option value; close enough to the listed contracts to price levels a short way from the
    current price, because every level is anchored to the live mid (only the change is used)."""
    if spot <= 0 or strike <= 0 or years <= 0 or vol <= 0:
        return max(0.0, (spot - strike) if right == "C" else (strike - spot))
    root_t = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * years) / (vol * root_t)
    d2 = d1 - vol * root_t
    if right == "C":
        return spot * _cdf(d1) - strike * math.exp(-rate * years) * _cdf(d2)
    return strike * math.exp(-rate * years) * _cdf(-d2) - spot * _cdf(-d1)


def _pairs(items, cast=float):
    out = {}
    for item in items:
        name, value = item.split(":")
        out[name.strip()] = cast(value)
    return out


class RiskPlanner:
    def __init__(self, cfg, store, universe):
        self.store = store
        self.universe = universe
        self.buffer = cfg.float("risk", "invalidation_buffer_atr")
        # Stop distance from the trigger in 15-minute ATRs (0 = no limit). Both files: invalidation beyond the
        # breakout level or the trigger low with an ATR buffer. A setup level further than max_stop_atr gives way to
        # the trigger bar's low (high for a PUT); the distance is then kept between min_stop_atr and max_stop_atr
        self.max_stop_atr = cfg.float("risk", "max_stop_atr")
        self.min_stop_atr = cfg.float("risk", "min_stop_atr")
        self.t1 = cfg.float("risk", "target1_r")
        self.t2 = cfg.float("risk", "target2_r")
        self.next_level = cfg.bool("risk", "use_next_level_for_t2")
        self.validity = _pairs(cfg.list("risk", "validity_min"), float)
        self.time_stop = _pairs(cfg.list("risk", "time_stop_bars"), int)
        self.max_sector = cfg.int("risk", "max_open_per_sector_direction")
        self.max_direction = cfg.int("risk", "max_open_per_direction")
        self.slip = cfg.float("risk", "entry_slippage_pct")
        self.tick = cfg.float("risk", "entry_tick")
        self.confirm_buffer = cfg.float("trigger", "confirm_buffer_atr")
        self.rate = cfg.float("risk", "risk_free_rate")
        # Bars and ATR behind the stop and targets of same-day contracts (Bader, Oct 19: 5 minutes); the other
        # contracts keep 15 minutes
        self.zero_levels_tf = cfg.str("risk", "zero_dte_levels_tf")
        if self.zero_levels_tf not in ("5m", "15m"):
            raise ValueError("[risk] zero_dte_levels_tf must be 5m or 15m")

    def _stop_distance(self, distance, atr15):
        """Entry-to-invalidation distance kept between min_stop_atr and max_stop_atr ATRs of the levels' bars."""
        if self.min_stop_atr > 0:
            distance = max(distance, self.min_stop_atr * atr15)
        if self.max_stop_atr > 0:
            distance = min(distance, self.max_stop_atr * atr15)
        return distance

    def plan(self, ctx, setup, trade_type, contract, now, levels_above, levels_below):
        direction = setup.direction
        atr15 = ctx.atr_15 or ((ctx.atr_h1 or 0) * 0.5) or ((ctx.atr_d or 0) * 0.25)
        if not atr15 or not ctx.price:
            return None
        last15 = ctx.m15.iloc[-1] if len(ctx.m15) else None
        # same-day contracts: the buffer, the trigger bar and the stop distance come from the 5-minute bars and their
        # ATR, so the stop and targets sit closer (Bader, Oct 19); without a 5-minute ATR the 15-minute one stays
        if trade_type == "zero_dte" and self.zero_levels_tf == "5m":
            atr5 = last(ctx.m5i.atr)
            if atr5:
                atr15 = atr5
                last15 = ctx.m5.iloc[-1] if len(ctx.m5) else None
        level = setup.level if setup.level is not None else ctx.price
        stop_ref = setup.stop_ref if setup.stop_ref is not None else level
        # Both files: the trigger is the 5m close beyond the level (an entry alert goes out only after it), and the
        # invalidation is beyond the breakout level OR the trigger low/high, with an ATR buffer. The entry is the
        # trigger, or the live price once beyond it; the stop is the tighter file option on the right side of the
        # entry, kept between min_stop_atr and max_stop_atr ATR15 from the entry (Bader). A stop always exists.
        fallback = max(self.min_stop_atr, self.buffer) * atr15
        if direction == "CALL":
            trigger = level + self.confirm_buffer * atr15
            entry = max(trigger, ctx.price)
            options = [min(stop_ref, level) - self.buffer * atr15]
            if last15 is not None:
                options.append(float(last15["low"]) - self.buffer * atr15)
            below = [s for s in options if s < entry]
            invalidation = max(below) if below else entry - fallback
            invalidation = entry - self._stop_distance(entry - invalidation, atr15)
            r = entry - invalidation
            target1 = entry + self.t1 * r
            target2 = entry + self.t2 * r
            if self.next_level:
                beyond = sorted(lv for lv in levels_above if target1 < lv < target2)
                if beyond:
                    target2 = beyond[0]
        else:
            trigger = level - self.confirm_buffer * atr15
            entry = min(trigger, ctx.price)
            options = [max(stop_ref, level) + self.buffer * atr15]
            if last15 is not None:
                options.append(float(last15["high"]) + self.buffer * atr15)
            above = [s for s in options if s > entry]
            invalidation = min(above) if above else entry + fallback
            invalidation = entry + self._stop_distance(invalidation - entry, atr15)
            r = invalidation - entry
            target1 = entry - self.t1 * r
            target2 = entry - self.t2 * r
            if self.next_level:
                beyond = sorted((lv for lv in levels_below if target2 < lv < target1), reverse=True)
                if beyond:
                    target2 = beyond[0]
        if r <= 0:
            return None
        ask = contract.get("ask") or 0.0
        entry_max = math.ceil(ask * (1.0 + self.slip) / self.tick) * self.tick if ask else None
        valid_min = self.validity.get(trade_type, 25)
        return {"trigger": trigger, "invalidation": invalidation, "r": r, "target1": target1, "target2": target2,
                "entry_max": entry_max, "valid_until": now + timedelta(minutes=valid_min), "valid_min": valid_min,
                "time_stop_bars": self.time_stop.get(trade_type, 8), "atr15": atr15}

    def contract_levels(self, contract, und_price, plan, now):
        """The stop and targets of the plan as contract prices. Each level is the live mid plus the Black-Scholes
        change from the current underlying to that level, with the contract's own IV and the time left to the
        16:00 expiry, so delta and its change with the price (gamma) are both in it. Without a usable IV the
        delta alone is used. Returns None when neither is available."""
        bid, ask = contract.get("bid"), contract.get("ask")
        if not bid or not ask:
            return None
        mid = (bid + ask) / 2.0
        spot = contract.get("underlying") or und_price
        if not spot:
            return None
        expiry = datetime.strptime(contract["expiration"], "%Y%m%d").replace(hour=16, tzinfo=ET)
        years = max((expiry - now).total_seconds(), 1800.0) / (365.0 * 24 * 3600)
        vol, delta, right, strike = contract.get("iv"), contract.get("delta"), contract["right"], contract["strike"]
        base = _black_scholes(spot, strike, years, vol, self.rate, right) if vol and vol > 0 else None

        def price_at(level):
            if base is not None:
                value = mid + _black_scholes(level, strike, years, vol, self.rate, right) - base
            elif delta is not None:
                value = mid + delta * (level - spot)
            else:
                return None
            return round(max(value, 0.01), 2)

        levels = {"opt_stop": price_at(plan["invalidation"]), "opt_target1": price_at(plan["target1"]),
                  "opt_target2": price_at(plan["target2"])}
        if None in levels.values():
            return None
        # the entry is the contract's ask when the underlying reaches the trigger (or the live ask when the price is
        # already beyond it), so the entry and its maximum match the moment the trade activates
        sign = 1 if right == "C" else -1
        ref = plan["trigger"] if sign * (plan["trigger"] - spot) > 0 else spot
        ref_mid = price_at(ref)
        if ref_mid is None:
            return None
        levels["opt_entry"] = round(ref_mid + (ask - mid), 2)
        levels["entry_max"] = math.ceil(levels["opt_entry"] * (1.0 + self.slip) / self.tick) * self.tick
        return levels

    def caps_ok(self, symbol, direction):
        # caps count distinct symbols (file: "multiple symbols can represent one risk"); another signal on a symbol
        # that already has an open one adds no new risk and takes no new slot
        rows = self.store.query("SELECT symbol FROM signals WHERE kind='ENTRY' AND state IN ('SENT', 'ACTIVE') AND "
                                "direction=?", (direction,))
        symbols = {r["symbol"] for r in rows}
        if symbol in symbols:
            return True, ""
        # the indexes (SPX, SPY, QQQ) are one market risk: together they take one slot of the direction cap, and a
        # new index signal while another index is open takes none
        def risk(s):
            return "index" if self.universe.get(s).sector == "index" else s
        risks = {risk(s) for s in symbols}
        if risk(symbol) in risks:
            return True, ""
        if len(risks) >= self.max_direction:
            return False, "%d open %s risks (max %d)" % (len(risks), direction, self.max_direction)
        sector = self.universe.get(symbol).sector
        same = {s for s in symbols if self.universe.get(s).sector == sector}
        if sector != "index" and len(same) >= self.max_sector:
            return False, "%d open %s alerts in sector %s (max %d)" % (len(same), direction, sector,
                                                                        self.max_sector)
        return True, ""
