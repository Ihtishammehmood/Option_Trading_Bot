"""Score v2 in shadow: the edge ratio, IV/RV, the declared cut-offs, and that nothing visible changes."""

import configparser
import json
import os

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.score_v2 import ScoreV2

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Cfg:
    """The duck-typed config the bot's own classes expect."""

    def __init__(self, over=None):
        self.p = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
        self.p.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
        self.over = over or {}

    def _get(self, s, k):
        return self.over.get((s, k), self.p.get(s, k))

    def bool(self, s, k):
        v = self._get(s, k)
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    def float(self, s, k):
        return float(self._get(s, k))

    def str(self, s, k):
        return str(self._get(s, k))

    def list(self, s, k):
        return [x.strip() for x in str(self._get(s, k)).replace("\n", " ").split(",") if x.strip()]


def v2(**over):
    return ScoreV2(Cfg({("score_v2", k): v for k, v in over.items()}), base_dir=BOT)


def row(bid=1.00, ask=1.10, delta=0.50, theta=0.05, iv=0.30):
    return {"bid": bid, "ask": ask, "delta": delta, "theta": theta, "iv": iv}


# --------------------------------------------------------------------------------------- the table
def test_the_committed_table_is_readable_and_covers_the_stock_watchlist():
    s = v2()
    assert len(s.table) >= 20
    assert s.meta.get("built")
    cfg = Cfg()
    for sym in cfg.list("watchlist", "companies"):
        assert sym in s.table, sym


def test_ndx_is_absent_and_that_yields_no_verdict_rather_than_a_guess():
    """Flagged in 2.8: there is no NDX history in this repository."""
    s = v2()
    assert "NDX" not in s.table
    got = s.assess("NDX", row(), "swing", 24000.0)
    assert got["verdict"] == "no_table" and got["ratio"] is None


def test_sigma_day_is_not_annualised_but_rv20_is():
    """The two are used differently: sigma_day scales a holding time, rv20 is compared with an IV."""
    t = json.load(open(os.path.join(BOT, "config", "expected_move.json"), encoding="utf-8"))
    for sym, v in list(t["symbols"].items())[:5]:
        assert 0.0 < v["sigma_day"] < 0.20, (sym, v["sigma_day"])      # a daily sigma
        assert 0.05 < v["rv20"] < 3.0, (sym, v["rv20"])                # an annualised vol
    assert t["_meta"]["rv20_annualised_with"] == 252


# ------------------------------------------------------------------------------------ holding time
def test_a_same_day_contract_holds_a_fraction_of_a_session_not_a_day():
    s = v2()
    assert s.hold_fraction("zero_dte", minutes_to_close=390) == 1.0
    assert abs(s.hold_fraction("zero_dte", minutes_to_close=195) - 0.5) < 1e-9
    assert s.hold_fraction("swing") == 10.0                            # [trade_types] hold_days


def test_a_vanished_holding_time_is_floored_so_the_expected_move_is_never_zero():
    s = v2()
    assert s.hold_fraction("zero_dte", minutes_to_close=0) > 0


# ------------------------------------------------------------------------------------ the two sides
def test_the_expected_move_scales_with_the_square_root_of_time():
    s = v2()
    one = s.expected_move("AAPL", "short_momentum", 100.0)             # hold_days 3
    four = s.expected_move("AAPL", "position", 100.0)                  # hold_days 20
    assert one and four and four > one
    sigma = s.table["AAPL"]["sigma_day"]
    assert abs(one - sigma * (3 ** 0.5) * 100.0) < 1e-9


def test_the_break_even_is_the_round_trip_spread_over_delta_plus_theta():
    s = v2(include_theta="false")
    be = s.break_even_move(row(bid=1.00, ask=1.10, delta=0.50, theta=0.05), "swing")
    assert abs(be - (0.10 / 0.50)) < 1e-9                              # 0.20 points of underlying
    with_theta = v2(include_theta="true").break_even_move(
        row(bid=1.00, ask=1.10, delta=0.50, theta=0.05), "swing")
    assert with_theta > be                                             # 10 days of theta is charged


def test_a_lower_delta_needs_a_bigger_move_to_break_even():
    """The leverage finding, arrived at from the cost side: a cheap OTM contract needs more to recover."""
    s = v2(include_theta="false")
    atm = s.break_even_move(row(delta=0.50), "swing")
    otm = s.break_even_move(row(delta=0.20), "swing")
    assert otm > atm


def test_missing_inputs_give_no_break_even_rather_than_a_wrong_one():
    s = v2()
    for bad in ({"bid": None, "ask": 1.1, "delta": 0.5}, {"bid": 1.0, "ask": None, "delta": 0.5},
                {"bid": 1.0, "ask": 1.1, "delta": None}, {"bid": 1.0, "ask": 1.1, "delta": 0.0}):
        assert s.break_even_move(bad, "swing") is None, bad


def test_iv_over_rv_uses_the_annualised_realised_vol():
    s = v2()
    rv = s.table["AAPL"]["rv20"]
    assert abs(s.iv_rv("AAPL", row(iv=rv)) - 1.0) < 1e-9
    assert s.iv_rv("AAPL", row(iv=None)) is None


# --------------------------------------------------------------------------------- the declared cut-offs
def test_the_cut_offs_are_the_declared_ones():
    s = v2()
    assert s.min_ratio == 1.0 and s.max_iv_rv == 1.3


def test_a_wide_spread_on_a_short_hold_fails_on_the_ratio():
    """Where the ratio actually bites: a same-day contract with half an hour left.

    On a MULTI-DAY hold the same spread passes comfortably - AAPL's expected move over three days is about 8
    points against a 1.8-point break-even - so the ratio is in practice a short-hold and 0DTE filter. Written
    out because a first version of this test asserted the opposite and the code was right.
    """
    s = v2()
    got = s.assess("AAPL", row(bid=1.00, ask=1.40, delta=0.30, iv=0.20), "zero_dte", 344.0,
                   minutes_to_close=30)
    assert got["verdict"] == "fail", got
    assert got["ratio"] < 1.0, got


def test_the_same_contract_passes_on_a_multi_day_hold():
    """The other half of the point above: holding time, not the spread alone, decides the ratio."""
    s = v2()
    got = s.assess("AAPL", row(bid=1.00, ask=1.40, delta=0.30, iv=0.20), "short_momentum", 344.0)
    assert got["ratio"] > 1.0, got


def test_expensive_volatility_fails_even_when_the_ratio_passes():
    s = v2()
    rv = s.table["AAPL"]["rv20"]
    tight = row(bid=1.00, ask=1.01, delta=0.60, theta=0.0, iv=rv * 2.0)
    got = s.assess("AAPL", tight, "position", 344.0)
    assert got["ratio"] > 1.0, got
    assert got["iv_rv"] > 1.3 and got["verdict"] == "fail"


def test_a_cheap_tight_contract_in_normal_volatility_passes():
    s = v2()
    rv = s.table["AAPL"]["rv20"]
    got = s.assess("AAPL", row(bid=2.00, ask=2.02, delta=0.60, theta=0.01, iv=rv), "position", 344.0)
    assert got["verdict"] == "pass" and got["ratio"] > 1.0 and got["iv_rv"] < 1.3


def test_the_regime_is_carried_through_but_does_not_decide():
    s = v2()
    a = s.assess("AAPL", row(), "swing", 344.0, regime_label="rising")
    b = s.assess("AAPL", row(), "swing", 344.0, regime_label="falling")
    assert a["regime"] == "rising" and b["regime"] == "falling"
    assert a["verdict"] == b["verdict"], "the regime is logged, not used as a gate"


def test_switched_off_returns_nothing_at_all():
    assert v2(enabled="false").assess("AAPL", row(), "swing", 344.0) is None


def test_an_unreadable_table_does_not_raise():
    s = v2(table="config/does_not_exist.json")
    assert s.table == {}
    assert s.assess("AAPL", row(), "swing", 344.0)["verdict"] == "no_table"


# -------------------------------------------------------------------------- nothing visible changes
def test_the_pipeline_only_logs_it():
    """It must reach `reasons` and nothing else - no decision, no message, no template value."""
    src = open(os.path.join(BOT, "signals", "pipeline.py"), encoding="utf-8").read()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "self.score_v2.assess(" in code
    assert 'record["reasons"].append(v2["note"])' in code
    # the verdict must not be read anywhere
    for forbidden in ('v2["verdict"] ==', 'if v2["verdict"]', 'v2["ratio"] >', 'values["score_v2"]'):
        assert forbidden not in code, forbidden


def test_the_note_is_one_line_and_names_both_cut_offs():
    s = v2()
    note = s.assess("AAPL", row(), "swing", 344.0)["note"]
    assert "\n" not in note
    assert "score_v2:" in note and "need >" in note and "need <" in note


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
