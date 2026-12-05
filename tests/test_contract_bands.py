"""The 1-7 day band is the default; same-day contracts only on SPY and QQQ.

The active preference list contains only v2.7 timeframes; the legacy 4H preference is not part of live selection.
"""

import configparser
import os

import conftest  # noqa: F401  (stubs settings and the clock)

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEEP = {"SPY", "QQQ"}
PREFERENCE_KEYS = ("prefer_1d", "prefer_1h", "prefer_15m")


def types():
    p = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    p.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    return p["trade_types"]


def listed(key):
    return [x.strip() for x in types()[key].split(",") if x.strip()]


def test_same_day_is_restricted_to_spy_and_qqq():
    roots = set(listed("zero_dte_roots"))
    assert roots == KEEP, roots
    assert "*" not in roots, "'*' means every root, which is what this decision removes"


def test_spx_is_not_included():
    """SPX's same-day root is SPXW; neither spelling may be in the list."""
    roots = set(listed("zero_dte_roots"))
    assert "SPX" not in roots and "SPXW" not in roots


def test_the_one_to_seven_day_band_is_first_on_every_timeframe():
    for key in PREFERENCE_KEYS:
        order = listed(key)
        assert order[0] == "short_momentum", (key, order)


def test_same_day_is_last_on_every_timeframe():
    for key in PREFERENCE_KEYS:
        order = listed(key)
        assert order[-1] == "zero_dte", (key, order)


def test_the_one_to_seven_band_really_is_one_to_seven_days():
    """The decision is about DTE, so the band behind the name has to be the right one."""
    min_dte, max_dte = [float(x) for x in types()["short_momentum"].split(",")[:2]]
    assert (min_dte, max_dte) == (1.0, 7.0)
    assert [float(x) for x in types()["zero_dte"].split(",")[:2]] == [0.0, 0.0]


def test_same_day_is_still_enabled_so_spy_and_qqq_can_use_it():
    """Restricting the roots must not switch the band off altogether."""
    assert "zero_dte" in listed("enabled")


def test_every_preferred_type_is_enabled():
    enabled = set(listed("enabled"))
    for key in PREFERENCE_KEYS:
        for name in listed(key):
            assert name in enabled, (key, name)
    assert "prefer_4h" not in types()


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
