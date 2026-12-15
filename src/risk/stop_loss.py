from __future__ import annotations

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
