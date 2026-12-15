import numpy as np
import pandas as pd

from src.indicators._smoothing import wilder as _wilder

def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder RSI. Constant series -> 50; all-gain -> 100."""
    d = close.diff()
    up, dn = _wilder(d.clip(lower=0), period), _wilder((-d).clip(lower=0), period)
    out = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    out = out.where(~((dn == 0) & (up > 0)), 100.0)
    return out.where(~((dn == 0) & (up == 0)), 50.0)

def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder ADX (needs ~2*period bars before first value)."""
    from src.indicators.volatility import true_range
    up, dn = high.diff(), -low.diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=high.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=high.index)
    atr_ = _wilder(true_range(high, low, close), period)
    pdi = 100 * _wilder(plus, period) / atr_
    mdi = 100 * _wilder(minus, period) / atr_
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return _wilder(dx.fillna(0).where(atr_.notna()), period)
