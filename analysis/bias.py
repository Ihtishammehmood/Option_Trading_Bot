"""Closed-bar multi-timeframe bias states used by the WSO v2.7 routing layer."""

from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from analysis.indicators import ema, sma
from core.bars import closed_bars_as_of

TIMEFRAME_SPECS = {
    "1M": ("SMA10", 11, ("SMA10",)),
    "1W": ("EMA20", 21, ("EMA20",)),
    "1D": ("EMA9/EMA21", 22, ("EMA9", "EMA21")),
    "1H": ("EMA20", 21, ("EMA20",)),
    "15m": ("EMA20", 21, ("EMA20",)),
    "5m": ("EMA9/EMA21", 22, ("EMA9", "EMA21")),
}
TIMEFRAMES = tuple(TIMEFRAME_SPECS)


@dataclass(frozen=True)
class TimeframeBias:
    timeframe: str
    state: str
    indicator: str
    bar_timestamp: str = None
    close: float = None
    moving_averages: dict = field(default_factory=dict)
    slopes: dict = field(default_factory=dict)
    reason: str = None

    def to_dict(self):
        return asdict(self)


def _bar_timestamp(frame):
    if frame.empty:
        return None
    return pd.Timestamp(frame.index[-1]).isoformat()


def _neutral(timeframe, reason, frame=None):
    indicator = TIMEFRAME_SPECS[timeframe][0]
    bar_timestamp = _bar_timestamp(frame) if frame is not None else None
    close = None
    if frame is not None and not frame.empty and "close" in frame.columns:
        value = pd.to_numeric(frame["close"], errors="coerce").iloc[-1]
        if pd.notna(value) and np.isfinite(value):
            close = float(value)
    return TimeframeBias(
        timeframe=timeframe,
        state="NEUTRAL",
        indicator=indicator,
        bar_timestamp=bar_timestamp,
        close=close,
        reason=reason,
    )


def calculate_timeframe_bias(frame, timeframe):
    """Calculate one bias using the last two values from completed bars only.

    The caller must pass completed bars. The bar timestamp in the result is
    the source frame's index value, not the processing time.
    """
    if timeframe not in TIMEFRAME_SPECS:
        raise ValueError("unsupported bias timeframe: %s" % timeframe)
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")
    if "close" not in frame.columns:
        return _neutral(timeframe, "DATA_UNAVAILABLE")

    minimum = TIMEFRAME_SPECS[timeframe][1]
    if len(frame) < minimum:
        if timeframe == "15m":
            reason = "FALLBACK_MISSING_15M"
        elif timeframe == "5m":
            reason = "FALLBACK_MISSING_5M"
        else:
            reason = "FALLBACK_INSUFFICIENT_HISTORY"
        return _neutral(timeframe, reason, frame)

    close = pd.to_numeric(frame["close"], errors="coerce")
    if close.iloc[-2:].isna().any() or not np.isfinite(close.iloc[-2:].to_numpy()).all():
        return _neutral(timeframe, "DATA_UNAVAILABLE", frame)

    if timeframe == "1M":
        moving = {"SMA10": sma(close, 10)}
        slope_keys = ("SMA10",)
    elif timeframe in ("1D", "5m"):
        moving = {"EMA9": ema(close, 9), "EMA21": ema(close, 21)}
        slope_keys = ("EMA9",)
    else:
        moving = {"EMA20": ema(close, 20)}
        slope_keys = ("EMA20",)

    averages = {name: float(values.iloc[-1]) for name, values in moving.items()}
    slopes = {name: float(values.iloc[-1] - values.iloc[-2]) for name, values in moving.items()
              if name in slope_keys}
    latest_close = float(close.iloc[-1])
    if not np.isfinite(list(averages.values())).all() or not np.isfinite(list(slopes.values())).all():
        return _neutral(timeframe, "DATA_UNAVAILABLE", frame)

    if timeframe in ("1D", "5m"):
        ema9, ema21 = averages["EMA9"], averages["EMA21"]
        slope = slopes["EMA9"]
        bullish = latest_close > ema9 > ema21 and slope > 0
        bearish = latest_close < ema9 < ema21 and slope < 0
    else:
        name = next(iter(averages))
        average = averages[name]
        slope = slopes[name]
        bullish = latest_close > average and slope > 0
        bearish = latest_close < average and slope < 0

    state = "BULLISH" if bullish else ("BEARISH" if bearish else "NEUTRAL")
    reason = None if state != "NEUTRAL" else "NEUTRAL_ALIGNMENT_OR_FLAT_SLOPE"
    return TimeframeBias(
        timeframe=timeframe,
        state=state,
        indicator=TIMEFRAME_SPECS[timeframe][0],
        bar_timestamp=_bar_timestamp(frame),
        close=latest_close,
        moving_averages=averages,
        slopes=slopes,
        reason=reason,
    )


def calculate_biases(bars_by_timeframe):
    """Return all six states in the canonical v2.7 timeframe order."""
    return {
        timeframe: calculate_timeframe_bias(bars_by_timeframe.get(timeframe, pd.DataFrame()), timeframe)
        for timeframe in TIMEFRAMES
    }


def calculate_biases_as_of(bars_by_timeframe, as_of, calendar):
    """Calculate all timeframe biases using only bars closed by the evaluation time."""
    frame_names = {
        "1M": "1mo",
        "1W": "1w",
        "1D": "1d",
        "1H": "1h",
        "15m": "15m",
        "5m": "5m",
    }
    closed = {
        timeframe: closed_bars_as_of(
            bars_by_timeframe.get(timeframe, pd.DataFrame()),
            frame_names[timeframe],
            as_of,
            calendar,
        )
        for timeframe in TIMEFRAMES
    }
    return calculate_biases(closed)
