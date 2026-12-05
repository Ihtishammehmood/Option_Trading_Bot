from datetime import datetime, time
from zoneinfo import ZoneInfo

import pandas as pd

import conftest  # noqa: F401
from core.bars import aggregate_completed_periods, closed_bars_as_of

NEW_YORK = ZoneInfo("America/New_York")


class Calendar:
    def __init__(self, days):
        self.days = days
        self.sessions = {
            day: (
                datetime.combine(day, time(9, 30), tzinfo=NEW_YORK),
                datetime.combine(day, time(16, 0), tzinfo=NEW_YORK),
            )
            for day in days
        }

    def session(self, day):
        return self.sessions.get(day)


def week_frame(days):
    return pd.DataFrame(
        {
            "open": [100.0 + idx for idx in range(len(days))],
            "high": [102.0 + idx for idx in range(len(days))],
            "low": [98.0 + idx for idx in range(len(days))],
            "close": [101.0 + idx for idx in range(len(days))],
            "volume": [1000.0] * len(days),
        },
        index=pd.DatetimeIndex(days),
    )


def test_weekly_and_monthly_bars_are_emitted_only_after_period_close():
    days = list(pd.bdate_range("2026-01-05", "2026-01-09").date)
    calendar = Calendar(days)
    daily = week_frame(days)

    before_close = aggregate_completed_periods(
        daily, "1w", calendar, datetime(2026, 1, 9, 15, 59, tzinfo=NEW_YORK)
    )
    after_close = aggregate_completed_periods(
        daily, "1w", calendar, datetime(2026, 1, 9, 16, 0, tzinfo=NEW_YORK)
    )
    monthly = aggregate_completed_periods(
        daily, "1mo", calendar, datetime(2026, 1, 9, 16, 0, tzinfo=NEW_YORK)
    )

    assert before_close.empty
    assert len(after_close) == len(monthly) == 1
    assert after_close.iloc[0].to_dict() == {
        "open": 100.0,
        "high": 106.0,
        "low": 98.0,
        "close": 105.0,
        "volume": 5000.0,
    }
    assert after_close.index[0].isoformat() == "2026-01-09T16:00:00-05:00"


def test_period_with_a_missing_session_is_not_treated_as_complete():
    days = list(pd.bdate_range("2026-01-05", "2026-01-09").date)
    calendar = Calendar(days)
    daily = week_frame(days[:-1])

    result = aggregate_completed_periods(
        daily, "1w", calendar, datetime(2026, 1, 9, 16, 0, tzinfo=NEW_YORK)
    )

    assert result.empty


def test_as_of_intraday_accessor_uses_actual_close_and_excludes_forming_bar():
    day = datetime(2026, 1, 5).date()
    calendar = Calendar([day])
    starts = pd.DatetimeIndex(
        [
            datetime(2026, 1, 5, 9, 30, tzinfo=NEW_YORK),
            datetime(2026, 1, 5, 9, 35, tzinfo=NEW_YORK),
        ]
    )
    bars = pd.DataFrame(
        {"open": [100.0, 101.0], "high": [101.0, 102.0], "low": [99.0, 100.0],
         "close": [100.5, 101.5], "volume": [10.0, 12.0]},
        index=starts,
    )

    result = closed_bars_as_of(
        bars, "5m", datetime(2026, 1, 5, 9, 35, tzinfo=NEW_YORK), calendar
    )

    assert len(result) == 1
    assert result.index[0] == pd.Timestamp(datetime(2026, 1, 5, 9, 35, tzinfo=NEW_YORK))
    assert result.iloc[0]["close"] == 100.5


def test_as_of_daily_accessor_waits_for_the_session_close():
    day = datetime(2026, 1, 5).date()
    calendar = Calendar([day])
    daily = week_frame([day])

    before_close = closed_bars_as_of(
        daily, "1d", datetime(2026, 1, 5, 15, 59, tzinfo=NEW_YORK), calendar
    )
    at_close = closed_bars_as_of(
        daily, "1d", datetime(2026, 1, 5, 16, 0, tzinfo=NEW_YORK), calendar
    )

    assert before_close.empty
    assert len(at_close) == 1
    assert at_close.index[0] == pd.Timestamp(datetime(2026, 1, 5, 16, 0, tzinfo=NEW_YORK))


def test_as_of_weekly_accessor_filters_by_the_period_close_timestamp():
    close_at = datetime(2026, 1, 9, 16, 0, tzinfo=NEW_YORK)
    weekly = week_frame([datetime(2026, 1, 9).date()])
    weekly.index = pd.DatetimeIndex([close_at])
    calendar = Calendar([close_at.date()])

    before_close = closed_bars_as_of(
        weekly, "1w", datetime(2026, 1, 9, 15, 59, tzinfo=NEW_YORK), calendar
    )
    at_close = closed_bars_as_of(weekly, "1w", close_at, calendar)

    assert before_close.empty
    assert len(at_close) == 1
