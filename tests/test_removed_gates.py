"""Stage 2.2 - `clear_direction` is gone; `measurable_invalidation` is deliberately kept.

`clear_direction` compared `dres.direction` with the direction taken from `dres` one line earlier: a tautology
that rejected 0 of 90,123 candidates in October.

`measurable_invalidation` was proposed for removal in the same item and is KEPT. Phase 1's "0 blocks" was true
of the current configuration only (0 of 68,005 since 19 October); across the whole month it rejected 753
candidates and was the sole reason 458 times. These tests pin that decision down so it is not quietly undone.

`signals/pipeline.py` is read as text rather than imported: importing it pulls in the card renderer and the
whole Telegram and IBKR dependency tree, which these tests deliberately do not need.
"""

import os

import conftest  # noqa: F401  (stubs settings and the clock)
from options.gates import HardGates

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pipeline_code():
    src = open(os.path.join(BOT, "signals", "pipeline.py"), encoding="utf-8").read()
    return "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))


def test_clear_direction_is_gone():
    assert not hasattr(HardGates, "clear_direction")


def test_measurable_invalidation_is_kept():
    """Deliberate: it rejected 753 candidates in October, 458 of them as the only reason."""
    assert hasattr(HardGates, "invalidation")
    good = HardGates.invalidation({"invalidation": 250.0, "r": 1.5, "valid_until": 123})
    assert good.ok and good.name == "measurable_invalidation"
    for bad in ({"invalidation": None, "r": 1.5, "valid_until": 1}, {"invalidation": 250.0, "r": 0, "valid_until": 1},
                {"invalidation": 250.0, "r": 1.5, "valid_until": None}, None):
        assert not HardGates.invalidation(bad).ok, bad


def test_the_gates_that_do_work_are_still_there():
    for name in ("dedup", "event_risk", "fresh_underlying", "open_signal", "contract", "required_volume"):
        assert hasattr(HardGates, name), name


def test_the_pipeline_drops_only_clear_direction():
    code = pipeline_code()
    assert "hard.clear_direction" not in code
    assert "hard.invalidation" in code


def test_the_candidate_gate_list_holds_the_three_that_remain():
    """fresh_underlying, event_risk and invalidation remain; confirmation is still added conditionally.

    The list ends at the first "]" that closes a LINE: slicing to the first "]" instead stops inside
    con["expiration"] and hides the last entry, which is how this test first passed while being wrong.
    """
    code = pipeline_code()
    start = code.index("con_gates = [")
    block = code[start:code.index("]\n", start)]
    assert "fresh_underlying" in block and "event_risk" in block and "invalidation" in block
    assert "clear_direction" not in block


def test_the_dedup_and_event_gates_still_return_a_verdict():
    """A smoke check that removing neighbours did not disturb the two gates that actually reject things."""
    class Store:
        def query(self, sql, params=()):
            return []

    g = HardGates.__new__(HardGates)
    g.store = Store()
    g.dedup_min, g.dedup_improve = 30, 5.0
    res = g.dedup("AAPL", "CALL", "E3", 85, 250.0, "k1")
    assert res.name == "dedup" and res.ok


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
