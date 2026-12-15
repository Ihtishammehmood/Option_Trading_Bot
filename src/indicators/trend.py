import pandas as pd

def ema(s: pd.Series, period: int) -> pd.Series:
    """Standard EMA (alpha=2/(n+1)), seeded with the first value; first n-1 values masked as warm-up."""
    out = s.ewm(span=period, adjust=False, min_periods=period).mean()
    return out

def session_vwap(df: pd.DataFrame) -> pd.Series:
    """Cumulative VWAP reset each session, using typical price (H+L+C)/3 of COMPLETED bars."""
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    day = df["bar_start"].dt.normalize()
    pv = (tp * df["volume"]).groupby(day).cumsum()
    vv = df["volume"].groupby(day).cumsum()
    return pv / vv.where(vv > 0)
