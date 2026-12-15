import pandas as pd

def previous_day_levels(df: pd.DataFrame) -> pd.DataFrame:
    """PDH/PDL = prior *trading session's* regular-hours high/low (known at the next open)."""
    day = df["bar_start"].dt.normalize()
    daily = df.groupby(day).agg(h=("high", "max"), l=("low", "min"))
    daily = daily.shift(1)
    return pd.DataFrame({"pdh": day.map(daily["h"]), "pdl": day.map(daily["l"])}, index=df.index)

def opening_range(df: pd.DataFrame, minutes: int = 15, session_open_minutes: int = 570) -> pd.DataFrame:
    """Opening-range high/low. Values are NaN for any bar that STARTS before the range is complete,
    so a bar's own close can never be compared against an unfinished range."""
    day = df["bar_start"].dt.normalize()
    mins = df["bar_start"].dt.hour * 60 + df["bar_start"].dt.minute
    in_or = (mins >= session_open_minutes) & (mins < session_open_minutes + minutes)
    orh = df["high"].where(in_or).groupby(day).transform("max")
    orl = df["low"].where(in_or).groupby(day).transform("min")
    ready = mins >= session_open_minutes + minutes
    return pd.DataFrame({"or_high": orh.where(ready), "or_low": orl.where(ready)}, index=df.index)
