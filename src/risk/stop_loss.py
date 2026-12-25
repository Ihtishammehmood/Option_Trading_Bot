from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Sequence

from src.core.config import DteStopProfile, StopLossConfig
from src.options.greeks import bs_price

log = logging.getLogger("risk")


# ---------------------------------------------------------------------------
# Legacy helpers (kept for backward compatibility with existing tests/callers)
# ---------------------------------------------------------------------------
def underlying_invalidation(direction: str, breakout_level: float, atr: float, mult: float) -> float:
    """CALL: level - mult*ATR; PUT: level + mult*ATR."""
    return breakout_level - mult * atr if direction == "BULLISH" else breakout_level + mult * atr


def premium_stop(entry: float, loss_pct: float) -> float:
    return entry * (1 - loss_pct)


def premium_targets(entry: float, loss_pct: float, r1: float, r2: float) -> tuple[float, float]:
    """R is defined as the premium-stop distance (entry*loss_pct). T1 = entry+r1*R, T2 = entry+r2*R."""
    R = entry * loss_pct
    return entry + r1 * R, entry + r2 * R


def underlying_breached(direction: str, close: float, level: float) -> bool:
    return close < level if direction == "BULLISH" else close > level


# ---------------------------------------------------------------------------
# New risk-based dynamic SL + 4 take-profit targets model
# ---------------------------------------------------------------------------
def _valid_pos(x) -> bool:
    try:
        f = float(x)
        return math.isfinite(f) and f > 0.0
    except (TypeError, ValueError):
        return False


def _valid_num(x) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def round_to_tick(price: float, tick_size: float) -> float:
    """Round price to the nearest valid contract tick increment using Decimal arithmetic."""
    tick = Decimal(str(tick_size))
    if tick <= 0:
        raise ValueError(f"tick_size must be positive, got {tick_size}")
    p = Decimal(str(price))
    return float((p / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick)


def select_dte_profile(dte: int | None, cfg: StopLossConfig) -> DteStopProfile | None:
    """Return the matching DTE stop profile for calendar DTE, or None if unsupported."""
    if dte is None:
        return None
    for p in cfg.profiles:
        if p.min_dte <= dte <= p.max_dte:
            return p
    return None


def confirmed_swing_low(lows: Sequence[float], lookback: int = 2) -> float | None:
    """Return the most recent confirmed swing low from completed bars [0..n-1] (zero look-ahead)."""
    n = len(lows)
    if lookback < 1 or n < 2 * lookback + 1:
        return None
    for i in range(n - 1 - lookback, lookback - 1, -1):
        val = float(lows[i])
        if not _valid_pos(val):
            continue
        left = [float(lows[j]) for j in range(i - lookback, i)]
        right = [float(lows[j]) for j in range(i + 1, i + lookback + 1)]
        if not all(_valid_pos(v) for v in left + right):
            continue
        if all(val < v for v in left) and all(val <= v for v in right):
            return val
    return None


def confirmed_swing_high(highs: Sequence[float], lookback: int = 2) -> float | None:
    """Return the most recent confirmed swing high from completed bars [0..n-1] (zero look-ahead)."""
    n = len(highs)
    if lookback < 1 or n < 2 * lookback + 1:
        return None
    for i in range(n - 1 - lookback, lookback - 1, -1):
        val = float(highs[i])
        if not _valid_pos(val):
            continue
        left = [float(highs[j]) for j in range(i - lookback, i)]
        right = [float(highs[j]) for j in range(i + 1, i + lookback + 1)]
        if not all(_valid_pos(v) for v in left + right):
            continue
        if all(val > v for v in left) and all(val >= v for v in right):
            return val
    return None


@dataclass
class TechnicalStopResult:
    underlying_stop_loss: float | None
    atr_stop: float | None
    structure_stop: float | None
    swing_used: float | None
    status: str          # OK | UNAVAILABLE
    method: str          # STRUCTURE_AND_ATR | ATR_ONLY_SWING_FALLBACK | INVALID_ATR | INVALID_INPUT
    reason: str = ""


def calculate_underlying_stop(
    direction: str,
    entry_price: float,
    atr: float,
    profile: DteStopProfile,
    swing_low: float | None = None,
    swing_high: float | None = None,
) -> TechnicalStopResult:
    """Calculate the dynamic underlying technical stop (farther valid protective level)."""
    if direction not in ("BULLISH", "BEARISH"):
        return TechnicalStopResult(None, None, None, None, "UNAVAILABLE", "INVALID_INPUT", f"invalid_direction:{direction}")
    if not _valid_pos(entry_price):
        return TechnicalStopResult(None, None, None, None, "UNAVAILABLE", "INVALID_INPUT", f"invalid_underlying_entry:{entry_price}")
    if not _valid_pos(atr):
        return TechnicalStopResult(None, None, None, None, "UNAVAILABLE", "INVALID_ATR", f"invalid_atr:{atr}")

    entry = float(entry_price)
    a = float(atr)
    if direction == "BULLISH":
        atr_stop = entry - profile.atr_multiplier * a
        if _valid_pos(swing_low):
            sw = float(swing_low)
            structure_stop = sw - profile.structure_buffer * a
            sl = min(structure_stop, atr_stop)
            method = "STRUCTURE_AND_ATR"
            reason = ""
        else:
            sw = None
            structure_stop = None
            sl = atr_stop
            method = "ATR_ONLY_SWING_FALLBACK"
            reason = "swing_low_unavailable"
    else:
        atr_stop = entry + profile.atr_multiplier * a
        if _valid_pos(swing_high):
            sw = float(swing_high)
            structure_stop = sw + profile.structure_buffer * a
            sl = max(structure_stop, atr_stop)
            method = "STRUCTURE_AND_ATR"
            reason = ""
        else:
            sw = None
            structure_stop = None
            sl = atr_stop
            method = "ATR_ONLY_SWING_FALLBACK"
            reason = "swing_high_unavailable"

    if not _valid_pos(sl):
        return TechnicalStopResult(None, atr_stop, structure_stop, sw, "UNAVAILABLE", "INVALID_STOP", f"non_positive_underlying_stop:{sl}")
    return TechnicalStopResult(sl, atr_stop, structure_stop, sw, "OK", method, reason)


def estimate_model_premium_stop(
    sl_underlying: float,
    strike: float,
    t_years: float,
    r: float,
    q: float,
    iv: float,
    is_call: bool,
    entry_bid: float | None = None,
    entry_ask: float | None = None,
) -> tuple[float | None, str]:
    """Estimate option executable bid at sl_underlying using existing BSM pricing and current spread."""
    if not _valid_pos(sl_underlying):
        return None, f"invalid_sl_underlying:{sl_underlying}"
    if not _valid_pos(strike):
        return None, f"invalid_strike:{strike}"
    if not _valid_pos(t_years):
        return None, f"invalid_time_to_expiry:{t_years}"
    if not _valid_pos(iv):
        return None, f"invalid_iv:{iv}"
    if not (_valid_num(r) and _valid_num(q)):
        return None, "invalid_rate_or_dividend"
    if not (_valid_pos(entry_bid) and _valid_pos(entry_ask) and float(entry_ask) >= float(entry_bid)):
        return None, "missing_or_invalid_bid_ask_for_executable_bid"

    try:
        theo_sl = float(bs_price(float(sl_underlying), float(strike), float(t_years), float(r), float(q), float(iv), bool(is_call)))
    except Exception as e:
        return None, f"bs_price_failed:{type(e).__name__}:{e}"
    if not math.isfinite(theo_sl):
        return None, f"non_finite_model_price:{theo_sl}"

    half_spread = 0.5 * (float(entry_ask) - float(entry_bid))
    est_bid = max(0.0, theo_sl - half_spread)
    return est_bid, "OK"


@dataclass
class ExitPlan:
    underlying_stop_loss: float | None = None
    premium_stop_loss: float | None = None
    initial_risk: float | None = None
    tp1: float | None = None
    tp2: float | None = None
    tp3: float | None = None
    tp4: float | None = None
    dte_profile: str = "UNAVAILABLE"
    stop_calculation_status: str = "UNAVAILABLE"   # OK | INVALID | UNAVAILABLE
    stop_calculation_method: str = ""
    reason: str = ""
    sl_cap: float | None = None
    sl_model: float | None = None
    tick_size: float = 0.01

    def as_dict(self) -> dict:
        return dict(
            underlying_stop_loss=self.underlying_stop_loss,
            premium_stop_loss=self.premium_stop_loss,
            initial_risk=self.initial_risk,
            tp1=self.tp1,
            tp2=self.tp2,
            tp3=self.tp3,
            tp4=self.tp4,
            dte_profile=self.dte_profile,
            stop_calculation_status=self.stop_calculation_status,
            stop_calculation_method=self.stop_calculation_method,
        )


def calculate_exit_plan(
    *,
    direction: str,
    dte: int | None,
    underlying_entry: float,
    atr: float,
    entry_premium: float,
    stop_cfg: StopLossConfig,
    target_multipliers: Sequence[float] = (1.0, 1.5, 2.0, 3.0),
    swing_low: float | None = None,
    swing_high: float | None = None,
    strike: float | None = None,
    t_years: float | None = None,
    r: float | None = None,
    q: float = 0.0,
    iv: float | None = None,
    entry_bid: float | None = None,
    entry_ask: float | None = None,
    tick_size: float | None = None,
) -> ExitPlan:
    """Compute dynamic underlying SL, premium SL (model vs DTE cap), fixed initial R, and TP1-TP4."""
    tick = float(tick_size) if _valid_pos(tick_size) else float(stop_cfg.default_tick_size)
    profile = select_dte_profile(dte, stop_cfg)
    if profile is None:
        label = f"UNSUPPORTED({dte} DTE)" if dte is not None else "UNAVAILABLE"
        reason = f"unsupported_dte_profile:{dte}"
        log.warning("exit_plan unavailable: %s", reason)
        return ExitPlan(dte_profile=label, stop_calculation_status="UNAVAILABLE", stop_calculation_method="UNSUPPORTED_DTE", reason=reason, tick_size=tick)

    if not _valid_pos(entry_premium):
        reason = f"invalid_entry_premium:{entry_premium}"
        log.warning("exit_plan rejected: %s", reason)
        return ExitPlan(dte_profile=profile.name, stop_calculation_status="INVALID", stop_calculation_method="INVALID_ENTRY_PREMIUM", reason=reason, tick_size=tick)

    tech = calculate_underlying_stop(direction, underlying_entry, atr, profile, swing_low=swing_low, swing_high=swing_high)
    if tech.status != "OK" or tech.underlying_stop_loss is None:
        log.warning("exit_plan unavailable: %s", tech.reason)
        return ExitPlan(dte_profile=profile.name, stop_calculation_status="UNAVAILABLE", stop_calculation_method=tech.method, reason=tech.reason, tick_size=tick)

    entry = float(entry_premium)
    sl_cap = entry * (1.0 - profile.max_loss_pct)
    sl_model, model_reason = estimate_model_premium_stop(
        tech.underlying_stop_loss,
        strike if strike is not None else float("nan"),
        t_years if t_years is not None else float("nan"),
        r if r is not None else float("nan"),
        q,
        iv if iv is not None else float("nan"),
        direction == "BULLISH",
        entry_bid=entry_bid,
        entry_ask=entry_ask,
    )

    if sl_model is not None:
        raw_sl = max(sl_model, sl_cap)
        prem_method = "MODEL_STOP" if sl_model >= sl_cap else "CAP_FLOOR"
        reason = tech.reason
    else:
        raw_sl = sl_cap
        prem_method = "MODEL_FALLBACK"
        reason = ";".join(x for x in (tech.reason, f"model_fallback:{model_reason}") if x)
        log.warning("exit_plan MODEL_FALLBACK (%s %s): %s", direction, profile.name, model_reason)

    method = f"{tech.method}|{prem_method}"
    sl_premium = round_to_tick(raw_sl, tick)

    if sl_premium >= entry:
        why = f"stop_not_below_entry(sl={sl_premium},entry={entry})"
        log.warning("exit_plan rejected: %s", why)
        return ExitPlan(underlying_stop_loss=tech.underlying_stop_loss, premium_stop_loss=sl_premium, dte_profile=profile.name,
                        stop_calculation_status="INVALID", stop_calculation_method=method, reason=why, sl_cap=sl_cap, sl_model=sl_model, tick_size=tick)

    if _valid_pos(entry_bid) and sl_premium >= float(entry_bid):
        why = f"stop_at_or_above_entry_bid(sl={sl_premium},bid={entry_bid})"
        log.warning("exit_plan rejected: %s", why)
        return ExitPlan(underlying_stop_loss=tech.underlying_stop_loss, premium_stop_loss=sl_premium, dte_profile=profile.name,
                        stop_calculation_status="INVALID", stop_calculation_method=method, reason=why, sl_cap=sl_cap, sl_model=sl_model, tick_size=tick)

    initial_risk = round(entry - sl_premium, 10)
    if not _valid_pos(initial_risk):
        why = f"non_positive_initial_risk(R={initial_risk})"
        log.warning("exit_plan rejected: %s", why)
        return ExitPlan(underlying_stop_loss=tech.underlying_stop_loss, premium_stop_loss=sl_premium, initial_risk=initial_risk,
                        dte_profile=profile.name, stop_calculation_status="INVALID", stop_calculation_method=method, reason=why,
                        sl_cap=sl_cap, sl_model=sl_model, tick_size=tick)

    if len(target_multipliers) != 4 or any(not _valid_pos(m) for m in target_multipliers):
        why = f"invalid_target_multipliers:{target_multipliers}"
        log.warning("exit_plan rejected: %s", why)
        return ExitPlan(underlying_stop_loss=tech.underlying_stop_loss, premium_stop_loss=sl_premium, initial_risk=initial_risk,
                        dte_profile=profile.name, stop_calculation_status="INVALID", stop_calculation_method=method, reason=why,
                        sl_cap=sl_cap, sl_model=sl_model, tick_size=tick)

    tps = [round_to_tick(entry + float(m) * initial_risk, tick) for m in target_multipliers]
    if any(not _valid_pos(t) for t in tps) or not (tps[0] < tps[1] < tps[2] < tps[3]):
        why = f"invalid_or_duplicate_targets:{tps}"
        log.warning("exit_plan rejected: %s", why)
        return ExitPlan(underlying_stop_loss=tech.underlying_stop_loss, premium_stop_loss=sl_premium, initial_risk=initial_risk,
                        tp1=tps[0], tp2=tps[1], tp3=tps[2], tp4=tps[3], dte_profile=profile.name,
                        stop_calculation_status="INVALID", stop_calculation_method=method, reason=why,
                        sl_cap=sl_cap, sl_model=sl_model, tick_size=tick)

    return ExitPlan(
        underlying_stop_loss=tech.underlying_stop_loss,
        premium_stop_loss=sl_premium,
        initial_risk=initial_risk,
        tp1=tps[0],
        tp2=tps[1],
        tp3=tps[2],
        tp4=tps[3],
        dte_profile=profile.name,
        stop_calculation_status="OK",
        stop_calculation_method=method,
        reason=reason,
        sl_cap=sl_cap,
        sl_model=sl_model,
        tick_size=tick,
    )
