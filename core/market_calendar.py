"""Market calendar (holidays and early closes from pandas_market_calendars) and the clock offset against IBKR."""

import logging
from datetime import date, datetime, time, timedelta

import pandas as pd
import pandas_market_calendars as mcal

from settings import ET, now_et

logger = logging.getLogger("calendar")


class Clock:
    """Local clock corrected by the offset measured against the IBKR server time at connect.
    Every data age in the bot is measured with this clock."""

    def __init__(self):
        self.offset_s = 0.0

    def set_offset(self, server_utc, max_abs_s):
        """IBKR server time has one-second resolution (truncated), so the middle of that second is used.
        An offset above max_abs_s is not applied: TWS reported a server time 22 s behind a correct PC clock right
        after a connectivity loss (Sep 29), so a large gap means the reported time is wrong, not the PC clock."""
        local = datetime.now(server_utc.tzinfo)
        offset = (server_utc - local).total_seconds() + 0.5
        if abs(offset) > max_abs_s:
            self.offset_s = 0.0
            logger.warning("IBKR server time is %+.1f s from the PC clock (limit %.0f s): not applied, check the PC "
                           "time sync if this repeats", offset, max_abs_s)
            return
        self.offset_s = offset
        logger.info("Clock offset against IBKR server time: %+.3f s (applied to all data ages)", self.offset_s)

    def now(self):
        return now_et() + timedelta(seconds=self.offset_s)


CLOCK = Clock()


class MarketCalendar:
    # 800 days ahead (audit F5): the schedule is built once at start, and with 60 days a bot running two months
    # without a restart saw every day as closed. Every lookup compares against a given day, so future days change
    # nothing else
    def __init__(self, days_back=800, days_forward=800):
        self.cal = mcal.get_calendar("NYSE")
        today = now_et().date()
        schedule = self.cal.schedule(start_date=today - timedelta(days=days_back),
                                     end_date=today + timedelta(days=days_forward))
        self.sessions = {}
        for idx, row in schedule.iterrows():
            day = idx.date() if hasattr(idx, "date") else idx
            open_et = row["market_open"].tz_convert(ET).to_pydatetime()
            close_et = row["market_close"].tz_convert(ET).to_pydatetime()
            self.sessions[day] = (open_et, close_et)
        self.days = sorted(self.sessions)
        logger.info("Market calendar loaded: %d sessions from %s to %s", len(self.days), self.days[0], self.days[-1])

    def is_session(self, day):
        return day in self.sessions

    def session(self, day):
        return self.sessions.get(day)

    def open_close(self, day):
        return self.sessions[day]

    def options_close(self, day, late_close):
        """Index and broad ETF options trade 15 minutes after the stock close."""
        _open, close = self.sessions[day]
        return close + timedelta(minutes=15) if late_close else close

    def is_open(self, moment=None):
        moment = moment or CLOCK.now()
        sess = self.sessions.get(moment.date())
        if not sess:
            return False
        return sess[0] <= moment < sess[1]

    def minutes_since_open(self, moment=None):
        moment = moment or CLOCK.now()
        sess = self.sessions.get(moment.date())
        if not sess:
            return None
        return (moment - sess[0]).total_seconds() / 60.0

    def minutes_to_close(self, moment=None, late_close=False):
        moment = moment or CLOCK.now()
        if moment.date() not in self.sessions:
            return None
        close = self.options_close(moment.date(), late_close)
        return (close - moment).total_seconds() / 60.0

    def previous_sessions(self, day, count):
        """The last `count` sessions strictly before `day`."""
        result = [d for d in self.days if d < day]
        return result[-count:]

    def last_session_on_or_before(self, day):
        result = [d for d in self.days if d <= day]
        return result[-1] if result else None

    def next_session_after(self, day):
        for d in self.days:
            if d > day:
                return d
        return None

    def trading_days_between(self, start_day, end_day):
        """Number of sessions after start_day up to and including end_day."""
        return len([d for d in self.days if start_day < d <= end_day])

    def add_trading_days(self, day, count):
        later = [d for d in self.days if d > day]
        if count <= 0 or not later:
            return day
        return later[min(count, len(later)) - 1]

    def session_fraction(self, moment):
        """Fraction of the regular session elapsed at `moment` (0 before the open, 1 after the close)."""
        sess = self.sessions.get(moment.date())
        if not sess:
            return 1.0
        total = (sess[1] - sess[0]).total_seconds()
        done = (moment - sess[0]).total_seconds()
        return max(0.0, min(1.0, done / total))

    def current_or_last_session(self, moment=None):
        moment = moment or CLOCK.now()
        day = moment.date()
        if day in self.sessions and moment >= self.sessions[day][0]:
            return day
        return self.last_session_on_or_before(day - timedelta(days=1))
