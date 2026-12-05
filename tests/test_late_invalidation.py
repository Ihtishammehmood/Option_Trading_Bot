"""Stage 1.4 - the invalidation check must look at every bar since the alert, not only the latest one.

October defect: on 18 of 81 pre-trigger invalidations the alert was cancelled more than five minutes after the
level broke, the worst case 25 minutes. The check tested `mstop.iloc[-1]`, so a cycle that was skipped, delayed
or busy elsewhere lost the breaking bar for good.
"""

from datetime import datetime, timedelta

import pandas as pd

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.state import SignalManager

ET = conftest.ET
T0 = datetime(2026, 10, 22, 10, 0, tzinfo=ET)


def bars(closes, start=T0, minutes=15):
    """A stop-bar frame, one bar per `minutes`, indexed by bar start."""
    idx = [start + timedelta(minutes=minutes * i) for i in range(len(closes))]
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes}, index=pd.Index(idx))


def call(invalidation=100.0):
    return {"id": "s1", "invalidation": invalidation}


def put(invalidation=100.0):
    return {"id": "s1", "invalidation": invalidation}


first = SignalManager._first_break


def test_nothing_breaks():
    assert first(bars([101, 102, 103]), call(), 1, T0) is None


def test_the_latest_bar_breaks():
    """The case the old code did catch - kept so the fix cannot regress it."""
    assert first(bars([101, 102, 99]), call(), 1, T0) == T0 + timedelta(minutes=30)


def test_a_bar_in_the_middle_breaks_and_recovers():
    """THE DEFECT. The level broke on bar 2 and price came back: the old check saw only bar 3 and did nothing."""
    assert first(bars([101, 99, 103]), call(), 1, T0) == T0 + timedelta(minutes=15)


def test_the_first_of_several_breaks_is_returned():
    """The cancellation must be stamped by the break, not by the cycle that noticed it."""
    assert first(bars([101, 99, 98, 97]), call(), 1, T0) == T0 + timedelta(minutes=15)


def test_bars_before_the_floor_are_ignored():
    """A break that happened before the alert went out is not this alert's business."""
    frame = bars([95, 101, 102])
    assert first(frame, call(), 1, T0 + timedelta(minutes=15)) is None


def test_a_put_breaks_upwards():
    assert first(bars([99, 101, 98]), put(), -1, T0) == T0 + timedelta(minutes=15)
    assert first(bars([99, 98, 97]), put(), -1, T0) is None


def test_exactly_at_the_level_does_not_break():
    """The rule is a close BEYOND the level; equality is not a break, as the original comparison had it."""
    assert first(bars([100.0, 100.0]), call(), 1, T0) is None


def test_an_empty_or_missing_frame_is_safe():
    assert first(bars([]), call(), 1, T0) is None
    assert first(None, call(), 1, T0) is None
    assert first(bars([99]), {"id": "s1", "invalidation": None}, 1, T0) is None


def test_a_long_gap_in_cycles_still_cancels_on_the_right_bar():
    """25 minutes of missed cycles: the break is still found, and found at the bar that broke."""
    frame = bars([101, 102, 99, 103, 104, 105], minutes=5)
    assert first(frame, call(), 1, T0) == T0 + timedelta(minutes=10)


def test_five_minute_stop_bars_behave_the_same():
    frame = bars([101, 99], minutes=5)
    assert first(frame, call(), 1, T0) == T0 + timedelta(minutes=5)


if __name__ == "__main__":
    import sys
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   %s" % name)
            except AssertionError as exc:
                fails += 1
                print("FAIL %s: %s" % (name, exc))
    print("%d failed" % fails)
    sys.exit(1 if fails else 0)
