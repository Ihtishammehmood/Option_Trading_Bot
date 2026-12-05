"""Stage 1.5 - EXPIRED is now NOT_TRIGGERED, and nothing may read the old name blindly.

EXPIRED ("the alert never became a trade") and EXPIRY ("it became a trade and was held to expiry") differed by
two letters and meant opposite things, which is an easy way to mis-sum any report (Phase 1 defect 4). Rows
written before the rename keep the old value, so every reader has to accept both spellings - that is what these
tests pin down, along with the property that no two outcome names are near-twins again.
"""

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.recorder import NOT_TRIGGERED_ANY, OUTCOME_KEYS
from signals.state import CLOSING_MESSAGE, LEGACY_OUTCOMES, NOT_TRIGGERED


def test_the_new_name():
    assert NOT_TRIGGERED == "NOT_TRIGGERED"


def test_the_old_name_still_maps():
    assert LEGACY_OUTCOMES == {"EXPIRED": "NOT_TRIGGERED"}


def test_both_spellings_are_counted():
    """Historical rows must keep counting, or every report silently loses 66 October alerts."""
    assert set(NOT_TRIGGERED_ANY) == {"NOT_TRIGGERED", "EXPIRED"}
    for name in NOT_TRIGGERED_ANY:
        assert name in OUTCOME_KEYS, name


def test_both_spellings_still_owe_their_message():
    for name in NOT_TRIGGERED_ANY:
        assert CLOSING_MESSAGE[name] == ("followup_expired", ("expired",)), name


def test_expiry_is_untouched():
    """EXPIRY and T1_THEN_EXPIRY keep their meaning: entered, held to expiry."""
    assert "EXPIRY" in OUTCOME_KEYS and "T1_THEN_EXPIRY" in OUTCOME_KEYS
    assert "EXPIRY" not in NOT_TRIGGERED_ANY


def test_no_two_live_outcome_names_are_near_twins():
    """The point of the rename. EXPIRED/EXPIRY were an edit distance of 2 apart; nothing live may be again.

    The legacy spelling is excluded because it is kept on purpose for old rows and is never written again.
    """
    def distance(a, b):
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
            prev = cur
        return prev[-1]

    live = [o for o in OUTCOME_KEYS if o not in LEGACY_OUTCOMES]
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            assert distance(a, b) > 2, "%s and %s are only %d edits apart" % (a, b, distance(a, b))


def test_the_sources_no_longer_write_the_old_name():
    """A bare outcome="EXPIRED" anywhere would reintroduce the defect."""
    import os
    import re
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("state.py", "recorder.py"):
        src = open(os.path.join(os.path.dirname(here), "signals", name), encoding="utf-8").read()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        assert not re.search(r'outcome\s*=\s*"EXPIRED"', code), name
        assert not re.search(r'outcome"?\]?\s*==\s*"EXPIRED"', code), name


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
