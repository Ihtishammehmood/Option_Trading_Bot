from datetime import datetime, timedelta

import pytest

from options.ctg import american_option_price, evaluate_ctg
from options.selection import Selector
from options.tiers import TierRules
from signals.circuit_breakers import V27CircuitBreakers, equity_drawdown_pct, has_consecutive_stopouts
from signals.state import SignalManager
from settings import ET


def test_delta_tiers_are_exhaustive_at_boundaries_and_use_explicit_stops():
    rules = TierRules(0.20, 0.40, 0.60, {"ITM": 0.30, "ATM": 0.40, "OTM": 0.50})

    assert rules.classify(0.19) is None
    assert rules.classify(-0.20) == "OTM"
    assert rules.classify(0.40) == "OTM"
    assert rules.classify(-0.41) == "ATM"
    assert rules.classify(0.599) == "ATM"
    assert rules.classify(-0.60) == "ITM"
    assert rules.premium_stops == {"ITM": 0.30, "ATM": 0.40, "OTM": 0.50}


def test_strict_symbols_cannot_select_otm_and_must_meet_higher_liquidity():
    class PassingGates:
        def contract(self, row, direction, trade_type, band, ib_price):
            return True, False, []

    selector = Selector.__new__(Selector)
    selector.gates = PassingGates()
    selector.bands = {"short_momentum": (1, 7, 0.45, 0.65)}
    selector.enabled = ["short_momentum"]
    selector.rank_top = 10
    selector.keep = 10
    selector.tier_rules = TierRules(0.20, 0.40, 0.60, {"ITM": 0.30, "ATM": 0.40, "OTM": 0.50})
    selector.strict_symbols = {"MSTR"}
    selector.strict_min_oi = 500
    selector.strict_min_volume = 100
    selector.strict_spread_cap = 0.08
    selector.strict_otm_allowed = False
    contracts = {
        "otm": {
            "key": "otm", "root": "MSTR", "right": "C", "dte": 1, "delta": 0.30,
            "expiration": "20261204", "bid": 1.00, "ask": 1.02, "open_interest": 1000, "volume": 200,
        },
        "atm": {
            "key": "atm", "root": "MSTR", "right": "C", "dte": 1, "delta": 0.50,
            "expiration": "20261204", "bid": 1.00, "ask": 1.05, "open_interest": 1000, "volume": 200,
        },
    }

    _trade_type, selected, _funnel, rejections = selector.select(
        contracts, "CALL", "15m", "MSTR", 100.0, only="short_momentum", v27_eligible_only=True
    )

    assert [contract["key"] for contract in selected] == ["atm"]
    assert rejections["strict_symbol_otm_disallowed"] == 1
    assert selector.strict_contract_rejection("MSTR", contracts["atm"]) is None
    assert selector.strict_contract_rejection("MSTR", dict(contracts["atm"], bid=1.00, ask=1.20)) == \
        "strict_symbol_spread"


def test_american_binomial_price_respects_intrinsic_value():
    value = american_option_price(80, 100, 0.25, 0.35, 0.08, "P", steps=60)

    assert value >= 20


def test_ctg_uses_quote_age_spread_iv_shock_and_emh_cutoffs():
    now = datetime(2026, 12, 3, 10, 0, tzinfo=ET)
    contract = {
        "bid": 2.40,
        "ask": 2.50,
        "quote_ts": now - timedelta(seconds=1),
        "iv": 0.50,
        "underlying": 100.0,
        "strike": 100.0,
        "right": "C",
        "expiration": "20261218",
    }
    plan = {"target1": 105.0, "invalidation": 98.0}
    result = evaluate_ctg(
        contract,
        plan,
        now,
        3,
        adverse_iv_shock=0.10,
        commission_round_trip=1.30,
        risk_free_rate=0.04,
        dividend_yield=0.0,
        min_reward_risk=1.50,
        max_emh_fraction=0.85,
    )

    assert result.passed
    assert result.reason == "CTG_PASS"
    assert result.reward_risk >= 1.50
    assert result.breakeven_move <= result.expected_move * 0.85
    assert result.stressed_iv == pytest.approx(0.45)

    stale = dict(contract, quote_ts=now - timedelta(seconds=6))
    stale_result = evaluate_ctg(stale, plan, now, 3)
    assert not stale_result.passed
    assert stale_result.reason == "CTG_STALE_QUOTE"


def test_circuit_drawdown_is_peak_to_trough_and_bounded():
    assert equity_drawdown_pct([50, -50], 0.10) > 0
    assert equity_drawdown_pct([-100] * 100, 0.10) < 100
    with pytest.raises(ValueError):
        equity_drawdown_pct([-10], 0)


def test_otm_suspension_requires_three_adjacent_stopouts():
    assert has_consecutive_stopouts(["PREMIUM_STOP", "INVALIDATED", "INVALIDATED_AFTER_T1"], 3)
    assert not has_consecutive_stopouts(["PREMIUM_STOP", "TARGET", "INVALIDATED"], 3)


def test_closed_trade_returns_do_not_use_a_stale_last_bid_as_exit_price():
    assert V27CircuitBreakers._return_pct({"opt_entry": 2.0, "last_opt_bid": 1.0}) is None
    assert V27CircuitBreakers._return_pct({"opt_entry": 2.0, "exit_price": 1.5}) == pytest.approx(-25.0)


def test_eod_close_window_is_exactly_1545_new_york_and_covers_seven_dte_or_less():
    before = datetime(2026, 12, 3, 15, 44, tzinfo=ET)
    at_close = datetime(2026, 12, 3, 15, 45, tzinfo=ET)

    assert not SignalManager.eod_close_required("20261203", before)
    assert SignalManager.eod_close_required("20261203", at_close)
    assert SignalManager.eod_close_required("20261210", at_close)
    assert not SignalManager.eod_close_required("20261211", at_close)
