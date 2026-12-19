"""NYSE session calendar (rule-based, DST-correct via zoneinfo) and 5-minute bar-close scheduling."""
from __future__ import annotations
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
from dateutil.easter import easter

NY = ZoneInfo("America/New_York")


def _nth_weekday(y, m, wd, n):
    d = date(y, m, 1)
    d += timedelta(days=(wd - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(y, m, wd):
    d = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - wd) % 7)


def _observed(d: date, saturday_to_friday=True):
    if d.weekday() == 5:
        return d - timedelta(days=1) if saturday_to_friday else None
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(y: int) -> set[date]:
    h = {_nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3), easter(y) - timedelta(days=2), _last_weekday(y, 5, 0),
         _nth_weekday(y, 9, 0, 1), _nth_weekday(y, 11, 3, 4)}
    for d, sat_fri in ((date(y, 1, 1), False), (date(y, 6, 19), True), (date(y, 7, 4), True), (date(y, 12, 25), True)):
        o = _observed(d, sat_fri)
        if o:
            h.add(o)
    return h


class MarketCalendar:
    """Best-effort rule-based NYSE calendar. Use `extra_closures` / `early_closes` in config for ad-hoc closures
    (e.g. national days of mourning) the rules cannot know."""

    def __init__(self, extra_closures: list[str] | None = None, early_closes: dict[str, str] | None = None,
                 open_t: time = time(9, 30), close_t: time = time(16, 0)):
        self.extra = {date.fromisoformat(x) for x in (extra_closures or [])}
        self.early_over = {date.fromisoformat(k): time.fromisoformat(v) for k, v in (early_closes or {}).items()}
        self.open_t, self.close_t = open_t, close_t
        self._cache: dict[int, set[date]] = {}
        self.provider_days: dict[date, tuple | None] = {}      # from ThetaData; the MOST RESTRICTIVE of rule/provider wins

    def holidays(self, y: int) -> set[date]:
        if y not in self._cache:
            self._cache[y] = nyse_holidays(y) | {d for d in self.extra if d.year == y}
        return self._cache[y]

    def set_provider_days(self, days: dict):
        """Merge provider calendar entries ({date: None | (open, close)}). Ad-hoc closures the rules cannot know are caught here."""
        self.provider_days.update(days)

    def is_trading_day(self, d: date) -> bool:
        if d in self.provider_days and self.provider_days[d] is None:
            return False                                              # provider says closed (e.g. national day of mourning)
        return d.weekday() < 5 and d not in self.holidays(d.year)

    def early_close(self, d: date) -> time | None:
        if d in self.early_over:
            return self.early_over[d]
        if not self.is_trading_day(d):
            return None
        y = d.year
        if d == _nth_weekday(y, 11, 3, 4) + timedelta(days=1):
            return time(13, 0)                                          # day after Thanksgiving
        if d == date(y, 12, 24) or (d == date(y, 7, 3) and date(y, 7, 4).weekday() < 5):
            return time(13, 0)                                          # Christmas Eve / July 3 (when July 4 is a weekday)
        return None

    def session(self, d: date) -> tuple[pd.Timestamp, pd.Timestamp] | None:
        """(open, close) as tz-aware America/New_York timestamps, or None when closed."""
        if not self.is_trading_day(d):
            return None
        close, open_t = self.early_close(d) or self.close_t, self.open_t
        pv = self.provider_days.get(d)
        if pv:
            if pv[1] is not None: close = min(close, pv[1])            # earlier provider close wins
            if pv[0] is not None: open_t = max(open_t, pv[0])
        return (pd.Timestamp(datetime.combine(d, open_t), tz=NY), pd.Timestamp(datetime.combine(d, close), tz=NY))

    def last_sessions(self, before: date, n: int) -> list[tuple]:
        """The last `n` completed sessions strictly before `before` as [(date, expected_minutes)], oldest first."""
        out, d = [], before - timedelta(days=1)
        while len(out) < n and (before - d).days < n * 3 + 10:
            s = self.session(d)
            if s:
                out.append((d, int((s[1] - s[0]).total_seconds() // 60)))
            d -= timedelta(days=1)
        return out[::-1]

    def is_open(self, now_utc: pd.Timestamp) -> bool:
        et = now_utc.tz_convert(NY)
        s = self.session(et.date())
        return bool(s and s[0] <= et < s[1])

    def previous_boundary(self, now_utc: pd.Timestamp, minutes: int = 5) -> pd.Timestamp | None:
        """Latest COMPLETED `minutes` bar end (ET naive) inside today's session at `now`, else None."""
        et = now_utc.tz_convert(NY)
        s = self.session(et.date())
        if not s or et < s[0] + pd.Timedelta(minutes=minutes):
            return None
        b = et.floor(f"{minutes}min")
        b = min(b, s[1])
        return b.tz_localize(None)

    def next_boundary(self, now_utc: pd.Timestamp, minutes: int = 5) -> pd.Timestamp:
        """Next 5-minute boundary (UTC) during a session, rolling to the next open if closed."""
        et = now_utc.tz_convert(NY)
        for add in range(0, 10):
            d = et.date() + timedelta(days=add)
            s = self.session(d)
            if not s:
                continue
            cand = max(et.floor(f"{minutes}min") + pd.Timedelta(minutes=minutes), s[0] + pd.Timedelta(minutes=minutes)) if add == 0 else s[0] + pd.Timedelta(minutes=minutes)
            if cand <= s[1]:
                return cand.tz_convert("UTC")
        raise RuntimeError("no trading session found within 10 days")
