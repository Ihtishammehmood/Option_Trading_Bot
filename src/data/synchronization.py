"""Causal bar aggregation and higher-timeframe alignment (no lookahead)."""
from __future__ import annotations
import pandas as pd

AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


def resample_bars(df1m: pd.DataFrame, freq: str, session_open_minutes: int = 570) -> pd.DataFrame:
    """Aggregate 1m bars into `freq` bars anchored at the session open (09:30 ET).

    Output `bar_start`/`bar_end` are ET. `bar_end` is the nominal end of the interval; a bar is
    only emitted as *complete* if its last 1-minute constituent has been received, i.e. the bar's
    final minute exists. Partial trailing buckets (e.g. last 1h bar 15:30-16:00 is full, but
    an interrupted bucket is not) are dropped via the `complete` flag.
    """
    step = pd.Timedelta(freq)
    off = pd.Timedelta(minutes=session_open_minutes)
    d = df1m.copy()
    midnight = d["bar_start"].dt.normalize()
    bucket = midnight + off + ((d["bar_start"] - midnight - off) // step) * step
    g = d.groupby(bucket, sort=True)
    out = g.agg(**{k: (k, v) for k, v in AGG.items()}, n=("close", "size"), last_minute=("bar_start", "max"))
    out.index.name = "bar_start"
    out = out.reset_index()
    out["bar_end"] = out["bar_start"] + step
    expected_last = out["bar_end"] - pd.Timedelta(minutes=1)
    out["complete"] = out["last_minute"] >= expected_last
    out["symbol"] = df1m["symbol"].iloc[0] if len(df1m) else None
    return out.drop(columns=["last_minute"])


def align_higher_timeframe(base: pd.DataFrame, htf: pd.DataFrame, cols: list[str], suffix: str) -> pd.DataFrame:
    """Attach HTF columns to `base` bars using only HTF bars whose `bar_end` <= base `bar_end`.

    A 15m bar covering 09:30-09:45 is visible to the 5m bar ending 09:45 (completed at the same
    instant) but never to the 5m bars ending 09:35 or 09:40.
    """
    h = htf[htf["complete"]][["bar_end"] + cols].rename(columns={c: f"{c}{suffix}" for c in cols})
    h = h.sort_values("bar_end")
    b = base.sort_values("bar_end")
    return pd.merge_asof(b, h, on="bar_end", direction="backward", suffixes=("", suffix))
