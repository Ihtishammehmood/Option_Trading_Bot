import numpy as np
import pandas as pd
from src.core.enums import Regime


def _side(f: pd.DataFrame) -> pd.Series:
    """+1 bullish / -1 bearish / 0 otherwise, per ONE reference index (15m close vs EMA20, EMA20 vs EMA50)."""
    c, e20, e50 = f["close_15m"], f["ema20_15m"], f["ema50_15m"]
    valid = c.notna() & e20.notna() & e50.notna()
    bull = valid & (c > e20) & (e20 > e50)
    bear = valid & (c < e20) & (e20 < e50)
    return pd.Series(np.select([bull, bear], [1, -1], 0), index=f.index)


def compute_regime(spy: pd.DataFrame, qqq: pd.DataFrame) -> pd.Series:
    """Regime per 5m bar_end. BULLISH only if BOTH SPY and QQQ are bullish; BEARISH only if both bearish;
    everything else (disagreement, missing data) is NEUTRAL. SPX is not counted as an extra confirmation."""
    a = pd.DataFrame({"bar_end": spy["bar_end"], "s": _side(spy).to_numpy()})
    b = pd.DataFrame({"bar_end": qqq["bar_end"], "q": _side(qqq).to_numpy()})
    m = a.merge(b, on="bar_end", how="outer").sort_values("bar_end")
    m[["s", "q"]] = m[["s", "q"]].fillna(0)            # missing reference bar => not confirmed
    reg = np.select([(m.s == 1) & (m.q == 1), (m.s == -1) & (m.q == -1)],
                    [Regime.BULLISH.value, Regime.BEARISH.value], Regime.NEUTRAL.value)
    return pd.Series(reg, index=m["bar_end"].to_numpy(), name="regime")


def attach_regime(feat: pd.DataFrame, regime: pd.Series) -> pd.DataFrame:
    out = feat.copy()
    out["regime"] = out["bar_end"].map(regime).fillna(Regime.NEUTRAL.value)
    return out
