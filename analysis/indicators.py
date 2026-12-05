"""Standard indicators with pandas and numpy (no pandas_ta).

RSI and ATR use Wilder smoothing (ewm with alpha = 1/period). Bollinger width is (upper - lower) / middle and its
percentile is measured against the last `lookback` bars. VWAP is the running session VWAP from 1-minute bars.
"""

import numpy as np
import pandas as pd


def sma(series, period):
    return series.rolling(period, min_periods=period).mean()


def ema(series, period):
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def rsi(close, period=14):
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    return out.where(avg_loss != 0.0, 100.0)


def macd(close, fast=12, slow=26, signal=9):
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return line, sig, line - sig


def true_range(frame):
    prev_close = frame["close"].shift(1)
    ranges = pd.concat([frame["high"] - frame["low"], (frame["high"] - prev_close).abs(),
                        (frame["low"] - prev_close).abs()], axis=1)
    return ranges.max(axis=1)


def atr(frame, period=14):
    return true_range(frame).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def bollinger(close, period=20, num_std=2.0):
    mid = sma(close, period)
    std = close.rolling(period, min_periods=period).std(ddof=0)
    upper = mid + num_std * std
    lower = mid - num_std * std
    width = (upper - lower) / mid
    return mid, upper, lower, width


def rolling_percentile(series, lookback):
    """Percentile (0 to 100) of each value against the previous `lookback` values including itself."""
    def pct(window):
        last = window[-1]
        return 100.0 * (np.sum(window <= last) - 1) / max(1, len(window) - 1)
    return series.rolling(lookback, min_periods=max(10, lookback // 4)).apply(pct, raw=True)


def adx(frame, period=14):
    high, low = frame["high"], frame["low"]
    up = high.diff()
    down = -low.diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(frame)
    atr_w = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    plus_di = 100 * pd.Series(plus_dm, index=frame.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr_w
    minus_di = 100 * pd.Series(minus_dm, index=frame.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr_w
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean(), plus_di, minus_di


def session_vwap(frame_1m):
    """Running VWAP of the session from 1-minute bars (typical price times volume)."""
    if frame_1m.empty:
        return pd.Series(dtype=float)
    typical = (frame_1m["high"] + frame_1m["low"] + frame_1m["close"]) / 3.0
    volume = frame_1m["volume"]
    cum_vol = volume.cumsum().replace(0.0, np.nan)
    return (typical * volume).cumsum() / cum_vol


def pct_return(close, lookback):
    if len(close) <= lookback:
        return None
    base = close.iloc[-lookback - 1]
    if base == 0 or base != base:
        return None
    return float(close.iloc[-1] / base - 1.0) * 100.0


def last(series, default=None):
    if series is None or len(series) == 0:
        return default
    value = series.iloc[-1]
    if value is None or (isinstance(value, float) and value != value):
        return default
    return float(value)


def crossed_above(fast, slow, within):
    """True when fast moved from <= slow to > slow within the last `within` bars."""
    if len(fast) < within + 2:
        return False
    diff = (fast - slow).values
    for i in range(len(diff) - within, len(diff)):
        if i >= 1 and diff[i] > 0 >= diff[i - 1] and diff[i - 1] == diff[i - 1]:
            return True
    return False


def crossed_below(fast, slow, within):
    if len(fast) < within + 2:
        return False
    diff = (fast - slow).values
    for i in range(len(diff) - within, len(diff)):
        if i >= 1 and diff[i] < 0 <= diff[i - 1] and diff[i - 1] == diff[i - 1]:
            return True
    return False


class Bundle:
    """Indicators of one symbol on one timeframe, computed once per bar."""

    def __init__(self, frame, cfg, tf="1d"):
        self.frame = frame
        close = frame["close"]
        self.close = close
        self.ema10 = ema(close, 10)
        self.ema20 = ema(close, 20)
        self.ema25 = ema(close, 25)
        self.ema50 = ema(close, 50)
        self.sma20 = sma(close, 20)
        self.sma50 = sma(close, 50)
        self.sma200 = sma(close, 200)
        self.rsi = rsi(close, cfg.int("indicators", "rsi_period"))
        self.macd, self.macd_signal, self.macd_hist = macd(close, cfg.int("indicators", "macd_fast"),
                                                           cfg.int("indicators", "macd_slow"),
                                                           cfg.int("indicators", "macd_signal"))
        self.atr = atr(frame, cfg.int("indicators", "atr_period"))
        self.bb_mid, self.bb_upper, self.bb_lower, self.bb_width = bollinger(
            close, cfg.int("indicators", "bb_period"), cfg.float("indicators", "bb_std"))
        self.bb_width_pct = rolling_percentile(self.bb_width, cfg.int("indicators", "bb_width_lookback"))
        vol_avg_len = cfg.int("indicators", "volume_avg_daily" if tf == "1d" else "volume_avg_hourly")
        self.vol_avg = sma(frame["volume"], vol_avg_len).shift(1)
        self.adx, self.plus_di, self.minus_di = adx(frame, cfg.int("indicators", "adx_period"))
