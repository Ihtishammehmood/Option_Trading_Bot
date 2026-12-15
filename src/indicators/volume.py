import pandas as pd

def time_of_day_rvol(df: pd.DataFrame, lookback_sessions: int = 20, min_sessions: int = 10) -> pd.Series:
    """Relative volume = today's cumulative volume to this bar / average cumulative volume to the
    SAME time-of-day over the previous `lookback_sessions` sessions (current session excluded).
    NaN until `min_sessions` prior observations exist for that time slot.
    """
    day = df["bar_start"].dt.normalize()
    cum = df["volume"].groupby(day).cumsum()
    slot = df["bar_start"].dt.hour * 60 + df["bar_start"].dt.minute
    prior = cum.groupby(slot).transform(
        lambda s: s.shift(1).rolling(lookback_sessions, min_periods=min_sessions).mean())
    return cum / prior.where(prior > 0)
