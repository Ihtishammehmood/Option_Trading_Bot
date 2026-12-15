import numpy as np
import pandas as pd

def true_range(high, low, close) -> pd.Series:
    pc = close.shift(1)
    return pd.concat([high - low, (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1, skipna=False).where(pc.notna(), high - low)

def atr(high, low, close, period: int = 14) -> pd.Series:
    from src.indicators._smoothing import wilder
    return wilder(true_range(high, low, close), period)

def historical_volatility(daily_close: pd.Series, period: int = 20, trading_days: int = 252) -> pd.Series:
    """Annualised close-to-close realised vol from DAILY closes (log returns, sample std)."""
    return np.log(daily_close).diff().rolling(period).std() * np.sqrt(trading_days)

def iv_rank(iv: pd.Series, lookback: int) -> pd.Series:
    lo, hi = iv.rolling(lookback).min(), iv.rolling(lookback).max()
    return 100 * (iv - lo) / (hi - lo).replace(0, np.nan)

def iv_percentile(iv: pd.Series, lookback: int) -> pd.Series:
    return iv.rolling(lookback).apply(lambda w: 100.0 * (w[:-1] < w[-1]).mean(), raw=True)
