"""The forward-test channel: a strategy marked `shadow = true` posts there and nowhere else."""

import configparser
import os

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.pipeline import Pipeline

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Det:
    def __init__(self, fid):
        self.fid = fid


class Setup:
    def __init__(self, fids):
        self.entries = [Det(f) for f in fids]


class Ctx:
    class Info:
        channel = "companies"

    info = Info()


def pipe(shadow):
    p = Pipeline.__new__(Pipeline)

    class F:
        pass

    f = F()
    f.shadow = set(shadow)
    p.filters = f
    return p


def cfg():
    c = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    c.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    return c


def test_an_all_shadow_setup_goes_to_the_forward_test_channel():
    assert pipe({29, 30})._channel_for(Ctx(), Setup([29])) == "forward_test"
    assert pipe({29, 30})._channel_for(Ctx(), Setup([29, 30])) == "forward_test"


def test_a_live_setup_goes_to_its_normal_channel():
    assert pipe({29})._channel_for(Ctx(), Setup([17])) == "companies"


def test_a_mixed_setup_is_a_LIVE_alert():
    """The live filter would have produced this alert anyway; routing it away would REMOVE a subscriber alert."""
    assert pipe({29})._channel_for(Ctx(), Setup([29, 17])) == "companies"


def test_no_shadow_filters_means_nothing_is_rerouted():
    assert pipe(set())._channel_for(Ctx(), Setup([29])) == "companies"


def test_an_empty_setup_is_not_treated_as_shadow():
    """The empty set is a subset of everything, which would have routed every such alert to the test channel."""
    assert pipe({29})._channel_for(Ctx(), Setup([])) == "companies"


def test_the_channel_exists_in_the_config_and_ships_empty():
    """Empty means shadow alerts land in the outbox, which is the safe default until the channel exists."""
    c = cfg()
    assert c.has_option("telegram", "forward_test_chat_id")
    assert c.get("telegram", "forward_test_chat_id").strip() == ""


def test_telegram_out_knows_the_channel_and_does_not_require_it():
    src = open(os.path.join(BOT, "alerts", "telegram_out.py"), encoding="utf-8").read()
    assert '"forward_test"' in src
    i = src.index("missing = [n for n in")
    required = src[i:src.index(")", i)]          # just the tuple of REQUIRED channel names
    assert "forward_test" not in required, "an unset forward-test channel must not block live_send"


def test_the_shadow_flag_is_not_parsed_as_a_float():
    """Every other key in a [filter.NN] section is cast to float; `shadow = true` would raise at startup."""
    src = open(os.path.join(BOT, "analysis", "filters.py"), encoding="utf-8").read()
    i = src.index('if key in ("enabled", "tf"')
    line = src[i:src.index("\n", i)]
    assert "shadow" in line, line


def test_no_filter_ships_as_shadow():
    """Nothing is in forward test yet, so today's routing is unchanged for every alert."""
    c = cfg()
    flagged = [s for s in c.sections() if s.startswith("filter.")
               and str(c.get(s, "shadow", fallback="false")).strip().lower() in ("1", "true", "yes", "on")]
    assert flagged == [], flagged


def test_a_real_filterset_reads_the_flag():
    """End to end: a section with shadow = true lands in FilterSet.shadow and not in its parameters."""
    from analysis.filters import FilterSet

    c = cfg()
    c.set("filter.29", "shadow", "true")

    class Cfg:
        def section(self, name):
            return dict(c.items(name)) if c.has_section(name) else {}

        def bool(self, s, k):
            return str(c.get(s, k)).strip().lower() in ("1", "true", "yes", "on")

        def list(self, s, k):
            return [x.strip() for x in c.get(s, k).replace("\n", " ").split(",") if x.strip()]

        def str(self, s, k):
            return c.get(s, k)

        def int(self, s, k):
            return int(float(c.get(s, k)))

        def float(self, s, k):
            return float(c.get(s, k))

    fs = FilterSet(Cfg())
    assert 29 in fs.shadow
    assert "shadow" not in fs.params[29]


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
