"""Timestamp conventions: UTC internally, America/New_York for session logic."""
from __future__ import annotations
import pandas as pd

NY = "America/New_York"

def et_naive_to_utc(ts: pd.Series) -> pd.Series:
    """Localise naive exchange-time stamps to NY (DST aware) then convert to UTC."""
    return ts.dt.tz_localize(NY, ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")

def minutes_since_midnight(ts: pd.Series) -> pd.Series:
    return ts.dt.hour * 60 + ts.dt.minute

def parse_hhmm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)
