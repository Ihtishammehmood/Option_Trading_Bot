"""Decision C - IV Rank no longer gates and no longer scores, but is still measured.

Removed: the `iv` score axis, its sub-weights, `penalty_iv_mid`, and the `hard_reject` rejection. Kept: the IV
Rank measurement itself, which still feeds the alert details and which Phase 2's research plan uses.
"""

import configparser
import json
import os

import conftest  # noqa: F401  (stubs settings and the clock)

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cfg():
    p = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    p.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    return p


def source(*parts):
    return open(os.path.join(BOT, *parts), encoding="utf-8").read()


def code(*parts):
    return "\n".join(l for l in source(*parts).splitlines() if not l.lstrip().startswith("#"))


def test_the_weights_are_nine_axes_summing_to_100():
    """The scorer raises unless they sum to exactly 100 (signals/scoring.py), so this is load-bearing."""
    w = {k[2:]: float(v) for k, v in cfg()["scoring"].items() if k.startswith("w_")}
    assert "iv" not in w
    assert len(w) == 9
    assert abs(sum(w.values()) - 100.0) < 1e-6


def test_the_iv_sub_weights_and_penalty_are_gone():
    s = cfg()["scoring"]
    for key in ("iv_rank", "iv_delta", "iv_theta", "iv_vega", "penalty_iv_mid"):
        assert key not in s, key


def test_the_rejection_thresholds_are_gone_but_the_measurement_stays():
    s = cfg()["iv_rank"]
    for key in ("hard_reject", "reject_above", "preferred_below", "mid_points", "justify_flow_score"):
        assert key not in s, key
    for key in ("lookback_days", "min_history_days", "target_dte", "min_dte", "max_dte", "min_valid_iv"):
        assert key in s, key


def test_the_scorer_no_longer_takes_or_uses_iv_rank():
    src = code("signals", "scoring.py")
    assert "def score(self, ctx, setup, dres, regime, contract, trade_type, flow, confirm_ok, event_near)" in src
    assert 'axes["iv"]' not in src
    assert "iv_mid" not in src and "iv_pref" not in src


def test_the_pipeline_no_longer_rejects_on_iv_rank():
    src = code("signals", "pipeline.py")
    assert "iv_hard_reject" not in src
    assert "iv_reject" not in src
    assert "above the limit" not in src


def test_iv_rank_is_still_computed_and_still_shown():
    """Removing the vote must not remove the number: the details template and the research plan use it."""
    src = code("signals", "pipeline.py")
    assert "IVRank(" in src and "self.ivr.rank(" in src
    assert "{iv_rank}" in source("config", "templates", "alert_details.txt")


def test_delta_and_theta_suitability_is_still_enforced_by_the_gates():
    """The axis also carried delta/theta/vega fit. The contract gate still rejects outside the bands."""
    assert "max_theta_pct" in cfg()["selection"]
    gates = code("options", "gates.py")
    assert "contract_fit" in gates
    bands = cfg()["trade_types"]
    assert "short_momentum" in bands and len(bands["short_momentum"].split(",")) == 4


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
