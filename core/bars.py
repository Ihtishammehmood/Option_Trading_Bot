"""Bars for every symbol on every timeframe.

History (completed sessions) comes from the SQLite cache filled by IBData.backfill: daily, 30-minute and 5-minute.
Today comes from the live 1-minute keepUpToDate list. Intraday bars are anchored at the session open (09:30):
- 5m and 15m: history from 5-minute bars, today from 1-minute bars
- 1h and 4h: history from 30-minute bars, today from 1-minute bars
- 1d: history daily bars, today's forming bar from 1-minute bars
Only completed bars are returned unless include_forming=True. The forming bar is always marked, so a level that is
crossed by a forming bar is treated as provisional (no look-ahead).
"""

import logging
import threading
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from core.market_calendar import CLOCK
from settings import ET

logger = logging.getLogger("bars")

COLUMNS = ["open", "high", "low", "close", "volume"]
TF_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240}
HISTORY_SOURCE = {"5m": "5m", "15m": "5m", "1h": "30m", "4h": "30m"}
BIAS_TIMEFRAMES = {"5m", "15m", "1h", "1d", "1w", "1mo"}


def closed_bars_as_of(frame, timeframe, as_of, calendar):
    """Return bars whose actual close time is no later than an aware evaluation time.

    Intraday frames are indexed by bar start, daily frames by session date, and
    weekly/monthly frames by their completed close timestamp.
    """
    timeframe = timeframe.lower()
    if timeframe not in BIAS_TIMEFRAMES:
        raise ValueError("unsupported as-of timeframe: %s" % timeframe)
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")
    moment = pd.Timestamp(as_of)
    if moment.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    moment = moment.tz_convert(ET)
    if frame.empty:
        return frame.copy()
    if not frame.index.is_unique or not frame.index.is_monotonic_increasing:
        raise ValueError("bar timestamps must be unique and increasing")

    durations = {"5m": 5, "15m": 15, "1h": 60}
    positions, close_times = [], []
    for position, label in enumerate(frame.index):
        if timeframe == "1d":
            session = calendar.session(pd.Timestamp(label).date())
            if session is None:
                continue
            close_at = pd.Timestamp(session[1])
        elif timeframe in ("1w", "1mo"):
            close_at = pd.Timestamp(label)
            if close_at.tzinfo is None:
                raise ValueError("%s bars must be indexed by timezone-aware close timestamps" % timeframe)
            close_at = close_at.tz_convert(ET)
        else:
            start = pd.Timestamp(label)
            if start.tzinfo is None:
                raise ValueError("%s bars must have timezone-aware start timestamps" % timeframe)
            start = start.tz_convert(ET)
            session = calendar.session(start.date())
            if session is None:
                continue
            close_at = min(start + timedelta(minutes=durations[timeframe]), pd.Timestamp(session[1]))
        if close_at <= moment:
            positions.append(position)
            close_times.append(close_at)

    result = frame.iloc[positions].copy()
    result.index = pd.DatetimeIndex(close_times, name="closed_at")
    return result


def _rows_to_frame(rows):
    if not rows:
        return pd.DataFrame(columns=COLUMNS, index=pd.DatetimeIndex([], tz=ET))
    arr = np.array(rows, dtype=float)
    index = pd.to_datetime(arr[:, 0].astype("int64"), unit="s", utc=True).tz_convert(ET)
    return pd.DataFrame(arr[:, 1:6], index=index, columns=COLUMNS)


def aggregate(frame, minutes, calendar):
    """Aggregate intraday bars into `minutes` buckets anchored at each session open. Returns bars indexed by bucket
    start and a series with each bucket end (clipped at the session close)."""
    if frame.empty:
        return frame.copy(), pd.Series(dtype="datetime64[ns, America/New_York]")
    days = frame.index.date
    opens = {}
    closes = {}
    for day in set(days):
        sess = calendar.session(day)
        if sess:
            opens[day], closes[day] = sess
    open_series = pd.Series([opens.get(d) for d in days], index=frame.index)
    keep = open_series.notna().values
    frame = frame[keep]
    open_series = open_series[keep]
    if frame.empty:
        return frame.copy(), pd.Series(dtype="datetime64[ns, America/New_York]")
    open_ts = pd.to_datetime(open_series.values, utc=True).tz_convert(ET)
    offset_min = ((frame.index - open_ts).total_seconds() // 60).astype(int)
    bucket_min = (offset_min // minutes) * minutes
    bucket_start = open_ts + pd.to_timedelta(bucket_min, unit="m")
    grouped = frame.groupby(bucket_start)
    out = pd.DataFrame({
        "open": grouped["open"].first(),
        "high": grouped["high"].max(),
        "low": grouped["low"].min(),
        "close": grouped["close"].last(),
        "volume": grouped["volume"].sum(),
    })
    out.index = pd.DatetimeIndex(out.index).tz_convert(ET)
    ends = []
    for start in out.index:
        close = closes.get(start.date())
        end = start + timedelta(minutes=minutes)
        ends.append(min(end, close) if close is not None else end)
    return out, pd.Series(ends, index=out.index)


def aggregate_completed_periods(frame, timeframe, calendar, now):
    """Aggregate complete regular-session daily bars into complete weekly or monthly bars."""
    frequencies = {"1w": "W-FRI", "1mo": "M"}
    if timeframe not in frequencies:
        raise ValueError("unsupported period timeframe: %s" % timeframe)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if frame.empty:
        return pd.DataFrame(columns=COLUMNS, index=pd.DatetimeIndex([], tz=now.tzinfo))
    if not frame.index.is_unique:
        raise ValueError("daily bars must have unique dates")

    freq = frequencies[timeframe]
    dates = pd.DatetimeIndex(pd.to_datetime(frame.index)).date
    period_labels = [pd.Period(day, freq=freq) for day in dates]
    daily = frame.copy()
    daily.index = pd.Index(dates)

    sessions_by_period = {}
    for session_day in calendar.days:
        sessions_by_period.setdefault(pd.Period(session_day, freq=freq), []).append(session_day)

    rows, timestamps = [], []
    for period, group in daily.groupby(period_labels, sort=True):
        sessions = sessions_by_period.get(period, [])
        if not sessions:
            continue
        close_at = calendar.session(sessions[-1])[1]
        present = set(group.index)
        if close_at > now or any(day not in present for day in sessions):
            continue
        rows.append({
            "open": float(group["open"].iloc[0]),
            "high": float(group["high"].max()),
            "low": float(group["low"].min()),
            "close": float(group["close"].iloc[-1]),
            "volume": float(group["volume"].sum()),
        })
        timestamps.append(close_at)

    if not rows:
        return pd.DataFrame(columns=COLUMNS, index=pd.DatetimeIndex([], tz=now.tzinfo))
    return pd.DataFrame(rows, index=pd.DatetimeIndex(timestamps, name="closed_at"), columns=COLUMNS)


class BarStore:
    def __init__(self, calendar, universe, store, cfg):
        self.calendar = calendar
        self.universe = universe
        self.store = store
        self.rvol_sessions = cfg.int("indicators", "rvol_sessions")
        self.lock = threading.RLock()
        self.daily_hist = {}
        self.hist_agg = {}         # (symbol, tf) -> completed history frame
        self.today_1m = {}         # symbol -> {ts: row}
        self.forming_1m = {}       # symbol -> row
        self.session_day = None
        self.profile = {}          # symbol -> cumulative average volume by minute of session
        self.last_closed_min = {}  # symbol -> epoch of the last completed 1-minute bar start
        self._cache = {}

    # ------------------------------------------------------------------------------------------------ loading
    def load_history(self):
        """(Re)load completed history from the SQLite cache. Called at startup and before each new session."""
        with self.lock:
            self.today_1m = {}
            self.forming_1m = {}
            self.last_closed_min = {}
            self._cache = {}
        day = self.calendar.current_or_last_session()
        self.session_day = CLOCK.now().date() if self.calendar.is_session(CLOCK.now().date()) else day
        for info in self.universe.all():
            sym = info.symbol
            daily = _rows_to_frame(self.store.load_bars(sym, "1d"))
            if not daily.empty:
                daily.index = pd.DatetimeIndex([ts.date() for ts in daily.index])
                daily = daily[daily.index < pd.Timestamp(self.session_day)]
            self.daily_hist[sym] = daily
            for tf in ("5m", "15m", "1h", "4h"):
                source = _rows_to_frame(self.store.load_bars(sym, HISTORY_SOURCE[tf]))
                if not source.empty:
                    source = source[source.index.date < self.session_day]
                agg, _ends = aggregate(source, TF_MINUTES[tf], self.calendar)
                self.hist_agg[(sym, tf)] = agg
            self._build_profile(sym)
        logger.info("Bar history loaded for %d symbols (session %s)", len(self.daily_hist), self.session_day)

    def _build_profile(self, sym):
        """Average cumulative volume by minute of session from the last N sessions of 5-minute bars."""
        frame = self.hist_agg.get((sym, "5m"))
        if frame is None or frame.empty:
            self.profile[sym] = None
            return
        days = sorted(set(frame.index.date))[-self.rvol_sessions:]
        curves = []
        for day in days:
            sess = self.calendar.session(day)
            if not sess:
                continue
            part = frame[frame.index.date == day]
            if part.empty:
                continue
            total_min = int((sess[1] - sess[0]).total_seconds() // 60)
            curve = np.zeros(total_min + 1)
            offsets = ((part.index - sess[0]).total_seconds() // 60).astype(int) + 5
            cum = part["volume"].cumsum().values
            for off, value in zip(offsets, cum):
                if 0 <= off <= total_min:
                    curve[off:] = value
            knots = np.arange(0, total_min + 1, 5)
            curve = np.interp(np.arange(total_min + 1), knots, curve[knots])
            if total_min == 390:
                curves.append(curve)
        self.profile[sym] = np.mean(curves, axis=0) if curves else None

    # ------------------------------------------------------------------------------------------------ live input
    def on_new_bar(self, symbol, row):
        with self.lock:
            moment = datetime.fromtimestamp(row[0], ET)
            if moment.date() != self.session_day:
                if self.calendar.is_session(moment.date()) and moment.date() > (self.session_day or moment.date()):
                    logger.info("New session %s detected from live bars", moment.date())
                    self.session_day = moment.date()
                    self.today_1m = {}
                else:
                    return
            self.today_1m.setdefault(symbol, {})[row[0]] = row
            last = self.last_closed_min.get(symbol, 0)
            if row[0] > last:
                self.last_closed_min[symbol] = row[0]
            self._cache.pop(symbol, None)

    def close_session(self, close_ts):
        """At the session close no next bar arrives to complete the last minute, so its forming bar is taken as
        completed (audit F16). close_ts: epoch seconds of the close. Returns the number of symbols completed."""
        count = 0
        with self.lock:
            for symbol, row in list(self.forming_1m.items()):
                if row[0] >= close_ts or row[0] <= self.last_closed_min.get(symbol, 0):
                    continue
                if datetime.fromtimestamp(row[0], ET).date() != self.session_day:
                    continue
                self.today_1m.setdefault(symbol, {})[row[0]] = row
                self.last_closed_min[symbol] = row[0]
                self._cache.pop(symbol, None)
                count += 1
        return count

    def last_daily_date(self):
        """Latest completed day in the daily history of any symbol, or None without history."""
        dates = [frame.index[-1].date() for frame in self.daily_hist.values() if len(frame)]
        return max(dates) if dates else None

    def on_forming_bar(self, symbol, row):
        with self.lock:
            moment = datetime.fromtimestamp(row[0], ET)
            if moment.date() == self.session_day:
                self.forming_1m[symbol] = row

    # ------------------------------------------------------------------------------------------------ access
    def today_frame(self, symbol):
        with self.lock:
            rows = sorted(self.today_1m.get(symbol, {}).values())
        return _rows_to_frame(rows)

    def last_closed_minute(self, symbol):
        """Datetime (ET) of the start of the last completed 1-minute bar."""
        ts = self.last_closed_min.get(symbol)
        return datetime.fromtimestamp(ts, ET) if ts else None

    def get(self, symbol, tf, include_forming=False):
        """Bars for `tf` in 1m, 5m, 15m, 1h, 4h, 1d. Completed bars only unless include_forming."""
        key = (symbol, tf, include_forming)
        cached = self._cache.get(symbol, {}).get(key)
        if cached is not None:
            return cached
        frame = self._build(symbol, tf, include_forming)
        self._cache.setdefault(symbol, {})[key] = frame
        return frame

    def get_as_of(self, symbol, tf, as_of=None):
        """Get completed v2.7 bias bars as of `as_of`, labeled by their actual close times."""
        return closed_bars_as_of(self.get(symbol, tf), tf, as_of or CLOCK.now(), self.calendar)

    def _build(self, symbol, tf, include_forming):
        if tf in ("1w", "1mo"):
            daily = self.daily_hist.get(symbol, pd.DataFrame(columns=COLUMNS))
            return aggregate_completed_periods(daily, tf, self.calendar, CLOCK.now())
        today = self.today_frame(symbol)
        if include_forming and symbol in self.forming_1m:
            forming = _rows_to_frame([self.forming_1m[symbol]])
            if not forming.empty and (today.empty or forming.index[-1] > today.index[-1]):
                today = forming if today.empty else pd.concat([today, forming])
        last_closed = self.last_closed_minute(symbol)
        closed_until = (last_closed + timedelta(minutes=1)) if last_closed else None
        if tf == "1m":
            return today if include_forming else today[today.index <= last_closed] if last_closed else today
        if tf == "1d":
            hist = self.daily_hist.get(symbol, pd.DataFrame(columns=COLUMNS))
            if today.empty or not include_forming:
                return hist
            row = pd.DataFrame({"open": [today["open"].iloc[0]], "high": [today["high"].max()],
                                "low": [today["low"].min()], "close": [today["close"].iloc[-1]],
                                "volume": [today["volume"].sum()]},
                               index=pd.DatetimeIndex([pd.Timestamp(self.session_day)]))
            return pd.concat([hist, row])
        agg_today, ends = aggregate(today, TF_MINUTES[tf], self.calendar)
        if not include_forming and not agg_today.empty and closed_until is not None:
            agg_today = agg_today[[end <= closed_until for end in ends]]
        hist = self.hist_agg.get((symbol, tf))
        if hist is None or hist.empty:
            return agg_today
        if agg_today.empty:
            return hist
        return pd.concat([hist, agg_today])

    def forming_flag(self, symbol, tf):
        """True when the last bar returned with include_forming=True for `tf` is still forming."""
        if tf == "1d":
            return True
        last_closed = self.last_closed_minute(symbol)
        if last_closed is None:
            return False
        today = self.get(symbol, tf, include_forming=True)
        completed = self.get(symbol, tf, include_forming=False)
        return len(today) > len(completed)

    def invalidate_cache(self):
        self._cache = {}

    # ------------------------------------------------------------------------------------------------ volume
    def cumulative_volume_ratio(self, symbol, moment=None):
        """Today's cumulative volume against the average cumulative volume at the same minute of the session."""
        info = self.universe.get(symbol)
        vol_symbol = info.volume_proxy if not info.has_volume else symbol
        profile = self.profile.get(vol_symbol)
        if profile is None:
            return None
        today = self.today_frame(vol_symbol)
        if today.empty:
            return None
        moment = moment or CLOCK.now()
        sess = self.calendar.session(self.session_day)
        if not sess:
            return None
        minute = int(min(390, max(1, (moment - sess[0]).total_seconds() // 60)))
        expected = profile[min(minute, len(profile) - 1)]
        if expected <= 0:
            return None
        return float(today["volume"].sum()) / float(expected)

    def expected_bar_volume(self, symbol, start, minutes):
        """Usual volume of a `minutes` bar starting at `start` (ET) at that time of day, from the profile."""
        info = self.universe.get(symbol)
        vol_symbol = info.volume_proxy if not info.has_volume else symbol
        profile = self.profile.get(vol_symbol)
        sess = self.calendar.session(start.date())
        if profile is None or not sess:
            return None
        first = int((start - sess[0]).total_seconds() // 60)
        end = first + minutes
        if first < 0 or end > len(profile) - 1:
            return None
        expected = float(profile[end] - profile[first])
        return expected if expected > 0 else None

    def expected_day_fraction(self, symbol, moment=None):
        """Fraction of a normal day's volume that has usually traded by `moment` (from the profile)."""
        info = self.universe.get(symbol)
        vol_symbol = info.volume_proxy if not info.has_volume else symbol
        profile = self.profile.get(vol_symbol)
        if profile is None or profile[-1] <= 0:
            return self.calendar.session_fraction(moment or CLOCK.now())
        moment = moment or CLOCK.now()
        sess = self.calendar.session(self.session_day)
        if not sess:
            return 1.0
        minute = int(min(390, max(1, (moment - sess[0]).total_seconds() // 60)))
        return float(profile[min(minute, len(profile) - 1)] / profile[-1])
