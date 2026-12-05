from datetime import datetime, time
from zoneinfo import ZoneInfo

import pandas as pd

from analysis.bias import TIMEFRAMES, calculate_biases, calculate_biases_as_of, calculate_timeframe_bias

NEW_YORK = ZoneInfo("America/New_York")


class SessionCalendar:
    def __init__(self, day):
        self.day = day

    def session(self, day):
        if day != self.day:
            return None
        return (
            datetime.combine(day, time(9, 30), tzinfo=NEW_YORK),
            datetime.combine(day, time(16, 0), tzinfo=NEW_YORK),
        )


def frame(closes):
    index = pd.date_range("2026-01-01", periods=len(closes), freq="D", tz="UTC")
    return pd.DataFrame({"close": closes}, index=index)


def test_bias_engine_uses_the_specified_six_timeframes_and_ma_periods():
    rising = frame(list(range(1, 31)))
    biases = calculate_biases({
        "1M": rising.iloc[:11],
        "1W": rising.iloc[:21],
        "1D": rising.iloc[:22],
        "1H": rising.iloc[:21],
        "15m": rising.iloc[:21],
        "5m": rising.iloc[:22],
    })

    assert tuple(biases) == TIMEFRAMES
    assert all(result.state == "BULLISH" for result in biases.values())
    assert biases["1M"].indicator == "SMA10"
    assert biases["1W"].indicator == "EMA20"
    assert biases["1D"].indicator == "EMA9/EMA21"
    assert biases["1D"].slopes["EMA9"] > 0
    assert biases["5m"].slopes["EMA9"] > 0
    assert biases["1H"].bar_timestamp == rising.index[20].isoformat()


def test_flat_moving_averages_are_neutral_with_exact_zero_slope():
    flat = frame([10.0] * 22)

    daily = calculate_timeframe_bias(flat, "1D")
    monthly = calculate_timeframe_bias(flat.iloc[:11], "1M")

    assert daily.state == "NEUTRAL"
    assert daily.slopes["EMA9"] == 0.0
    assert monthly.state == "NEUTRAL"
    assert monthly.slopes["SMA10"] == 0.0


def test_dual_ema_price_between_averages_is_neutral():
    closes = list(range(30, 0, -1)) + [10.0]

    result = calculate_timeframe_bias(frame(closes), "5m")

    assert result.state == "NEUTRAL"
    assert result.moving_averages["EMA9"] < result.moving_averages["EMA21"]
    assert result.slopes["EMA9"] > 0


def test_bearish_alignment_uses_negative_ema9_slope():
    result = calculate_timeframe_bias(frame(list(range(40, 18, -1))), "1D")

    assert result.state == "BEARISH"
    assert result.slopes["EMA9"] < 0


def test_insufficient_history_returns_timeframe_specific_fallbacks():
    short = frame(list(range(1, 10)))

    monthly = calculate_timeframe_bias(short, "1M")
    assert monthly.reason == "FALLBACK_INSUFFICIENT_HISTORY"
    assert monthly.close == 9.0
    assert monthly.bar_timestamp == short.index[-1].isoformat()
    assert calculate_timeframe_bias(short, "1W").reason == "FALLBACK_INSUFFICIENT_HISTORY"
    assert calculate_timeframe_bias(short, "1D").reason == "FALLBACK_INSUFFICIENT_HISTORY"
    assert calculate_timeframe_bias(short, "15m").reason == "FALLBACK_MISSING_15M"
    assert calculate_timeframe_bias(short, "5m").reason == "FALLBACK_MISSING_5M"


def test_invalid_last_close_is_reported_as_unavailable():
    invalid = frame(list(range(1, 23)))
    invalid.iloc[-1, invalid.columns.get_loc("close")] = float("nan")

    result = calculate_timeframe_bias(invalid, "1D")

    assert result.state == "NEUTRAL"
    assert result.reason == "DATA_UNAVAILABLE"


def test_future_bars_cannot_change_bias_at_the_same_evaluation_time():
    day = datetime(2026, 1, 5).date()
    starts = pd.date_range(
        datetime(2026, 1, 5, 9, 30, tzinfo=NEW_YORK), periods=24, freq="5min"
    )
    intraday = pd.DataFrame(
        {"close": [float(value) for value in range(1, 25)]},
        index=starts,
    )
    as_of = datetime(2026, 1, 5, 11, 20, tzinfo=NEW_YORK)
    calendar = SessionCalendar(day)
    base_bars = {"5m": intraday.iloc[:22]}
    full_bars = {"5m": intraday}

    base = calculate_biases_as_of(base_bars, as_of, calendar)["5m"]
    with_future = calculate_biases_as_of(full_bars, as_of, calendar)["5m"]

    assert base.to_dict() == with_future.to_dict()
    assert pd.Timestamp(base.bar_timestamp).tz_convert("UTC") == pd.Timestamp(as_of).tz_convert("UTC")
