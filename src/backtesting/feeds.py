"""Backtrader feeds. Datetime = bar END (the moment the bar is complete). Extra lines carry causal indicators."""
from __future__ import annotations
import backtrader as bt
import numpy as np
import pandas as pd

EXTRA = ["vwap", "rsi", "adx", "atr", "rvol", "pdh", "pdl", "or_high", "or_low", "ema9", "ema21", "ema50", "regime_code"]
REGIME_CODE = {"BULLISH": 1, "NEUTRAL": 0, "BEARISH": -1}


class FeatureData(bt.feeds.PandasData):
    lines = tuple(EXTRA)
    params = tuple((c, -1) for c in EXTRA) + (("openinterest", None),)


def to_feed_frame(feat: pd.DataFrame) -> pd.DataFrame:
    f = feat.set_index("bar_end")
    out = pd.DataFrame({"open": f["open"], "high": f["high"], "low": f["low"], "close": f["close"], "volume": f["volume"]})
    for c in ["vwap", "rsi", "adx", "atr", "rvol", "pdh", "pdl", "or_high", "or_low"]:
        out[c] = f[c]
    out["ema9"], out["ema21"], out["ema50"] = f["ema9_15m"], f["ema21_15m"], f["ema50_15m"]
    out["regime_code"] = f["regime"].map(REGIME_CODE).astype(float)
    return out


def make_feed(df: pd.DataFrame, name: str) -> FeatureData:
    cols = {c: i + 1 for i, c in enumerate(df.columns)}   # explicit positional mapping (datetime = index)
    kw = dict(dataname=df, datetime=None, timeframe=bt.TimeFrame.Minutes, compression=5, name=name)
    for c in ("open", "high", "low", "close", "volume"):
        kw[c] = list(df.columns).index(c)
    for c in EXTRA:
        kw[c] = list(df.columns).index({"ema9": "ema9", "ema21": "ema21", "ema50": "ema50"}.get(c, c))
    kw["openinterest"] = None
    return FeatureData(**kw)


def make_clock(index: pd.DatetimeIndex) -> bt.feeds.PandasData:
    """Master clock feed: every distinct decision timestamp across the traded universe."""
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0.0}, index=index)
    return bt.feeds.PandasData(dataname=df, timeframe=bt.TimeFrame.Minutes, compression=5, name="__clock__",
                               openinterest=None)
