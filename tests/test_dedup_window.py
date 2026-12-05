"""Stage 1.2 - the repeat-alert gate must clear EVERY alert in the window, not only the most recent one.

The October defect: alert B beats A on score, then C beats B while repeating A exactly. Comparing against a
single `LIMIT 1` row let C through. 61 such alerts were sent in October.
"""

import time

import conftest  # noqa: F401  (import side effect: stubs settings and the clock)
from options.gates import HardGates


class FakeStore:
    """Only the two queries `dedup` makes. Rows come back newest first, as the real query orders them."""

    def __init__(self, signals=None):
        self.signals = list(signals or [])

    def query(self, sql, params=()):
        if "contract_key=?" in sql:                       # open_signal()
            return []
        symbol, direction, engine, since = params
        rows = [r for r in self.signals
                if r["symbol"] == symbol and r["direction"] == direction and r["engine"] == engine
                and r["created_ts"] >= since]
        return sorted(rows, key=lambda r: r["created_ts"], reverse=True)


class Cfg:
    def __init__(self, dedup_min=30, dedup_improve=5):
        self._v = {("dedup", "window_min"): dedup_min, ("dedup", "min_score_improve"): dedup_improve}

    def section(self, name):
        return {}

    def get(self, *a, **k):
        return None


def gates(signals, dedup_min=30, improve=5.0):
    g = HardGates.__new__(HardGates)              # bypass __init__ so no config file is read
    g.store = FakeStore(signals)
    g.dedup_min = dedup_min
    g.dedup_improve = improve
    return g


def alert(ts, score, level, symbol="AAPL", direction="CALL", engine="E3"):
    return {"created_ts": ts, "score": score, "level": level,
            "symbol": symbol, "direction": direction, "engine": engine}


NOW = int(time.time())


def test_no_recent_alert_passes():
    assert gates([]).dedup("AAPL", "CALL", "E3", 85, 250.0, "k1").ok


def test_exact_repeat_of_the_latest_is_blocked():
    """The case the old code did catch - kept so the fix cannot regress it."""
    prior = [alert(NOW - 120, 85, 250.0)]
    assert not gates(prior).dedup("AAPL", "CALL", "E3", 85, 250.0, "k1").ok


def test_repeat_of_an_EARLIER_alert_is_blocked():
    """THE DEFECT. C repeats A exactly but beats B on score, so the old LIMIT 1 comparison passed it."""
    prior = [alert(NOW - 600, 90, 250.0),       # A
             alert(NOW - 300, 80, 250.0)]       # B, lower score
    res = gates(prior).dedup("AAPL", "CALL", "E3", 90, 250.0, "k1")   # C == A
    assert not res.ok, "a repeat of an earlier alert in the window must be blocked"
    assert "repeat of 1 of 2" in res.note


def test_a_genuine_improvement_over_all_of_them_passes():
    prior = [alert(NOW - 600, 85, 250.0), alert(NOW - 300, 80, 250.0)]
    assert gates(prior).dedup("AAPL", "CALL", "E3", 95, 250.0, "k1").ok      # +10 over the best


def test_a_new_level_passes():
    prior = [alert(NOW - 600, 85, 250.0), alert(NOW - 300, 80, 250.0)]
    assert gates(prior).dedup("AAPL", "CALL", "E3", 85, 260.0, "k1").ok      # 4% away from both


def test_a_new_level_against_only_one_of_them_is_still_blocked():
    """Level moved away from B but is identical to A, and the score does not improve on A."""
    prior = [alert(NOW - 600, 85, 250.0), alert(NOW - 300, 85, 300.0)]
    assert not gates(prior).dedup("AAPL", "CALL", "E3", 85, 250.0, "k1").ok


def test_outside_the_window_is_ignored():
    prior = [alert(NOW - 40 * 60, 85, 250.0)]           # 40 minutes ago, window is 30
    assert gates(prior).dedup("AAPL", "CALL", "E3", 85, 250.0, "k1").ok


def test_other_symbol_side_or_engine_does_not_block():
    for field, value in (("symbol", "MSFT"), ("direction", "PUT"), ("engine", "E4")):
        prior = [alert(NOW - 120, 85, 250.0, **{field: value})]
        assert gates(prior).dedup("AAPL", "CALL", "E3", 85, 250.0, "k1").ok, field


def test_a_long_chain_cannot_walk_past_the_gate():
    """Five alerts two minutes apart, each +1 score: the sixth repeating the first must be blocked."""
    prior = [alert(NOW - (5 - i) * 120, 80 + i, 250.0) for i in range(5)]
    assert not gates(prior).dedup("AAPL", "CALL", "E3", 84, 250.0, "k1").ok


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
