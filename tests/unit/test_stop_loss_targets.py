import math
import pytest
from src.core.config import load_config
from src.notifications.message_templates import DEFAULT_TEMPLATES, render, signal_context
from src.risk.stop_loss import (
    calculate_exit_plan,
    calculate_underlying_stop,
    confirmed_swing_high,
    confirmed_swing_low,
    estimate_model_premium_stop,
    round_to_tick,
    select_dte_profile,
)

CFG = load_config()
STOP_CFG = CFG.stop_loss
MULTS = CFG.targets.multipliers


# ---------------------------------------------------------------------------
# Technical stop tests
# ---------------------------------------------------------------------------
def test_call_structural_and_atr_stops_pick_farther_level():
    prof = select_dte_profile(2, STOP_CFG)  # 1-3 DTE: mult=1.5, buf=0.25
    # Structural stop lower than ATR stop -> structural wins
    r1 = calculate_underlying_stop("BULLISH", entry_price=100.0, atr=2.0, profile=prof, swing_low=95.0)
    assert r1.status == "OK" and r1.method == "STRUCTURE_AND_ATR"
    assert r1.atr_stop == pytest.approx(97.0)
    assert r1.structure_stop == pytest.approx(94.5)
    assert r1.underlying_stop_loss == pytest.approx(94.5)
    # ATR stop lower than structural stop -> ATR wins
    r2 = calculate_underlying_stop("BULLISH", entry_price=100.0, atr=2.0, profile=prof, swing_low=99.0)
    assert r2.status == "OK" and r2.method == "STRUCTURE_AND_ATR"
    assert r2.structure_stop == pytest.approx(98.5)
    assert r2.underlying_stop_loss == pytest.approx(97.0)


def test_put_structural_and_atr_stops_pick_farther_level():
    prof = select_dte_profile(5, STOP_CFG)  # 4-10 DTE: mult=2.0, buf=0.50
    # Structural stop higher than ATR stop -> structural wins
    r1 = calculate_underlying_stop("BEARISH", entry_price=100.0, atr=2.0, profile=prof, swing_high=105.0)
    assert r1.status == "OK" and r1.method == "STRUCTURE_AND_ATR"
    assert r1.atr_stop == pytest.approx(104.0)
    assert r1.structure_stop == pytest.approx(106.0)
    assert r1.underlying_stop_loss == pytest.approx(106.0)
    # ATR stop higher than structural stop -> ATR wins
    r2 = calculate_underlying_stop("BEARISH", entry_price=100.0, atr=2.0, profile=prof, swing_high=101.0)
    assert r2.status == "OK" and r2.method == "STRUCTURE_AND_ATR"
    assert r2.structure_stop == pytest.approx(102.0)
    assert r2.underlying_stop_loss == pytest.approx(104.0)


def test_missing_swing_falls_back_to_atr_and_invalid_atr_unavailable():
    prof = select_dte_profile(0, STOP_CFG)
    r = calculate_underlying_stop("BULLISH", entry_price=100.0, atr=2.0, profile=prof, swing_low=None)
    assert r.status == "OK" and r.method == "ATR_ONLY_SWING_FALLBACK"
    assert r.underlying_stop_loss == pytest.approx(97.0)

    for bad_atr in (0.0, -1.0, float("nan"), float("inf")):
        rb = calculate_underlying_stop("BULLISH", entry_price=100.0, atr=bad_atr, profile=prof, swing_low=95.0)
        assert rb.status == "UNAVAILABLE" and rb.underlying_stop_loss is None


def test_confirmed_swing_has_no_lookahead_bias():
    lows = [10.0, 9.5, 9.0, 9.6, 9.8]  # pivot at index 2 (9.0) confirmed once index 4 arrives
    assert confirmed_swing_low(lows[:4], lookback=2) is None
    assert confirmed_swing_low(lows, lookback=2) == pytest.approx(9.0)
    # Appending future bar making index 4 lower cannot change index 2 before confirmation bars arrive
    assert confirmed_swing_low(lows + [8.0], lookback=2) == pytest.approx(9.0)

    highs = [10.0, 10.5, 11.2, 10.7, 10.4]
    assert confirmed_swing_high(highs[:4], lookback=2) is None
    assert confirmed_swing_high(highs, lookback=2) == pytest.approx(11.2)


# ---------------------------------------------------------------------------
# DTE profiles & premium stop tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("dte,expected_name,expected_cap_pct,expected_mult,expected_buf", [
    (0, "0 DTE", 0.35, 1.5, 0.25),
    (1, "1-3 DTE", 0.30, 1.5, 0.25),
    (3, "1-3 DTE", 0.30, 1.5, 0.25),
    (4, "4-10 DTE", 0.25, 2.0, 0.50),
    (10, "4-10 DTE", 0.25, 2.0, 0.50),
    (11, "11-20 DTE", 0.22, 2.25, 0.50),
    (14, "11-20 DTE", 0.22, 2.25, 0.50),
    (20, "11-20 DTE", 0.22, 2.25, 0.50),
    (21, "21-45 DTE", 0.20, 2.5, 0.50),
    (45, "21-45 DTE", 0.20, 2.5, 0.50),
])
def test_supported_dte_profiles(dte, expected_name, expected_cap_pct, expected_mult, expected_buf):
    p = select_dte_profile(dte, STOP_CFG)
    assert p is not None and p.name == expected_name
    assert p.max_loss_pct == expected_cap_pct
    assert p.atr_multiplier == expected_mult
    assert p.structure_buffer == expected_buf


@pytest.mark.parametrize("bad_dte", [-1, 46, 90])
def test_unsupported_dte_returns_unavailable(bad_dte):
    assert select_dte_profile(bad_dte, STOP_CFG) is None
    plan = calculate_exit_plan(
        direction="BULLISH", dte=bad_dte, underlying_entry=100.0, atr=2.0,
        entry_premium=8.0, stop_cfg=STOP_CFG, target_multipliers=MULTS,
    )
    assert plan.stop_calculation_status == "UNAVAILABLE"
    assert plan.stop_calculation_method == "UNSUPPORTED_DTE"
    assert plan.premium_stop_loss is None


def test_model_stop_vs_protection_floor_and_fallback():
    # Without bid/ask -> MODEL_FALLBACK uses protection cap (25% for 4-10 DTE -> 6.00)
    fb = calculate_exit_plan(
        direction="BULLISH", dte=5, underlying_entry=200.0, atr=2.0,
        entry_premium=8.0, stop_cfg=STOP_CFG, target_multipliers=MULTS,
        swing_low=195.0, strike=200.0, t_years=5 / 365, r=0.04, q=0.0, iv=0.30,
    )
    assert fb.stop_calculation_status == "OK"
    assert fb.stop_calculation_method == "STRUCTURE_AND_ATR|MODEL_FALLBACK"
    assert fb.premium_stop_loss == pytest.approx(6.00)

    # With valid pricing & tight spread -> model stop computed and max(model, cap) chosen
    m = calculate_exit_plan(
        direction="BULLISH", dte=5, underlying_entry=200.0, atr=1.0,
        entry_premium=5.00, stop_cfg=STOP_CFG, target_multipliers=MULTS,
        swing_low=199.0, strike=200.0, t_years=5 / 365, r=0.04, q=0.0, iv=0.30,
        entry_bid=4.90, entry_ask=5.00, tick_size=0.01,
    )
    assert m.stop_calculation_status == "OK"
    assert m.sl_model is not None and m.sl_cap == pytest.approx(3.75)
    assert m.premium_stop_loss == pytest.approx(round_to_tick(max(m.sl_model, m.sl_cap), 0.01))
    assert "MODEL_STOP" in m.stop_calculation_method or "CAP_FLOOR" in m.stop_calculation_method


def test_invalid_option_pricing_inputs_trigger_fallback():
    price, why = estimate_model_premium_stop(195.0, 200.0, 0.0, 0.04, 0.0, 0.30, True, 4.9, 5.0)
    assert price is None and "invalid_time_to_expiry" in why
    price2, why2 = estimate_model_premium_stop(195.0, 200.0, 0.05, 0.04, 0.0, -0.1, True, 4.9, 5.0)
    assert price2 is None and "invalid_iv" in why2


# ---------------------------------------------------------------------------
# Targets, rounding, validation, and Telegram display tests
# ---------------------------------------------------------------------------
def test_four_targets_exact_example_call_and_put():
    # Entry = $8.00, DTE=5 (25% cap -> SL=$6.00), R=$2.00
    # TP1=$10.00, TP2=$11.00, TP3=$12.00, TP4=$14.00
    for direction in ("BULLISH", "BEARISH"):
        plan = calculate_exit_plan(
            direction=direction, dte=5, underlying_entry=200.0, atr=2.0,
            entry_premium=8.00, stop_cfg=STOP_CFG, target_multipliers=MULTS,
            tick_size=0.01,
        )
        assert plan.stop_calculation_status == "OK"
        assert plan.premium_stop_loss == pytest.approx(6.00)
        assert plan.initial_risk == pytest.approx(2.00)
        assert (plan.tp1, plan.tp2, plan.tp3, plan.tp4) == (10.00, 11.00, 12.00, 14.00)


def test_tick_size_rounding_and_duplicate_target_rejection():
    assert round_to_tick(10.025, 0.05) == pytest.approx(10.05)
    assert round_to_tick(10.024, 0.05) == pytest.approx(10.00)
    # Very tiny option with large tick size collapses TP1 == TP2 -> rejected
    plan = calculate_exit_plan(
        direction="BULLISH", dte=2, underlying_entry=100.0, atr=1.0,
        entry_premium=0.10, stop_cfg=STOP_CFG, target_multipliers=MULTS,
        tick_size=0.05,
    )
    assert plan.stop_calculation_status == "INVALID"
    assert "duplicate" in plan.reason


def test_stop_at_or_above_entry_bid_rejected():
    # Entry ask=1.00, 21-45 DTE cap=0.80, but bid=0.75 -> sl (0.80) >= bid (0.75) => INVALID
    plan = calculate_exit_plan(
        direction="BULLISH", dte=30, underlying_entry=100.0, atr=1.0,
        entry_premium=1.00, stop_cfg=STOP_CFG, target_multipliers=MULTS,
        entry_bid=0.75, entry_ask=1.00, tick_size=0.01,
    )
    assert plan.stop_calculation_status == "INVALID"
    assert "stop_at_or_above_entry_bid" in plan.reason


def test_telegram_template_renders_sl_and_four_targets_without_recomputing_r():
    payload = dict(
        symbol="AAPL", direction="BULLISH", signal_type="CALL", strategy_version="1.0",
        contract_id="AAPL261229C00200000", expiration="2026-12-29", strike=200.0,
        option_ask=8.00, option_bid=7.80, underlying_stop_loss=195.0,
        premium_stop_loss=6.00, initial_risk=2.00,
        tp1=10.00, tp2=11.00, tp3=12.00, tp4=14.00,
        dte_profile="1-3 DTE", stop_calculation_status="OK",
        stop_calculation_method="STRUCTURE_AND_ATR|CAP_FLOOR",
        signal_id="SIG-1",
    )
    msg = render(DEFAULT_TEMPLATES["signal"], signal_context(payload))
    assert "Stop-Loss: $6.00" in msg
    assert "TP1: $10.00 (+1R)" in msg
    assert "TP2: $11.00 (+1.5R)" in msg
    assert "TP3: $12.00 (+2R)" in msg
    assert "TP4: $14.00 (+3R)" in msg
    assert "DTE Profile: 1-3 DTE" in msg
