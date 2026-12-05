from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from analysis.routing import BiasRouter, bucket_for_dte, build_route_audit, route_contract

NEW_YORK = ZoneInfo("America/New_York")


def router(require_5m_on_15m_confirm=False):
    return BiasRouter(
        neutral_daily_score_floors={
            "TREND": 80,
            "EXPANSION": 80,
            "RANGE": 85,
            "EVENT": 85,
        },
        e3_1day_min_score=85,
        zero_dte_cutoff=time(14, 30),
        require_5m_on_15m_confirm=require_5m_on_15m_confirm,
    )


def test_router_configuration_loads_the_provisional_spec_values():
    class Config:
        values = {
            ("v27_routing", "zero_dte_cutoff"): "14:30",
            ("v27_routing", "neutral_1d_trend_expansion_score"): 80,
            ("v27_routing", "neutral_1d_range_event_score"): 85,
            ("v27_routing", "e3_1day_reversal_min_score"): 85,
            ("v27_routing", "require_5m_on_15m_confirm"): False,
        }

        def str(self, section, key):
            return self.values[(section, key)]

        def float(self, section, key):
            return float(self.values[(section, key)])

        def bool(self, section, key):
            return bool(self.values[(section, key)])

    configured = BiasRouter.from_config(Config())
    trend = configured.route(
        biases(**{"1D": "NEUTRAL"}),
        "CALL",
        "1-Day",
        "confirmed_15m",
        score=80,
        regime="TREND_UP",
    )

    assert configured.zero_dte_cutoff == time(14, 30)
    assert trend.status == "ALLOW"
    assert trend.score_floor_applied == 80


def biases(**overrides):
    states = {
        "1M": "BULLISH",
        "1W": "BULLISH",
        "1D": "BULLISH",
        "1H": "BEARISH",
        "15m": "BULLISH",
        "5m": "BULLISH",
    }
    states.update(overrides)
    return {timeframe: {"state": state, "reason": None} for timeframe, state in states.items()}


def test_intraday_group_conflict_does_not_suppress_weekly_or_monthly_routes():
    bias_router = router()
    routes = bias_router.route_all(
        biases(**{"15m": "BEARISH"}),
        "CALL",
        "confirmed_15m",
        now=datetime(2026, 12, 3, 10, 0, tzinfo=NEW_YORK),
    )

    assert routes["0DTE"].status == "WATCH"
    assert routes["1-Day"].status == "WATCH"
    assert routes["1-Week"].status == "ALLOW"
    assert routes["1-Month"].status == "ALLOW"
    assert routes["1-Week"].one_hour_context == "BEARISH"
    assert routes["1-Week"].one_hour_decision == "INFO_ONLY"


def test_route_audit_captures_biases_and_all_four_independent_routes():
    audit = build_route_audit(
        router(),
        biases(**{"15m": "BEARISH"}),
        "CALL",
        "confirmed_15m",
        now=datetime(2026, 12, 3, 10, 0, tzinfo=NEW_YORK),
    )

    assert set(audit["biases"]) == {"1M", "1W", "1D", "1H", "15m", "5m"}
    assert set(audit["routes"]) == {"0DTE", "1-Day", "1-Week", "1-Month"}
    assert audit["routes"]["0DTE"]["reason"] == "CONFLICT_INTRADAY_BIAS"
    assert audit["routes"]["1-Week"]["status"] == "ALLOW"
    assert audit["routes"]["1-Month"]["status"] == "ALLOW"


def test_confirmed_0dte_has_specific_five_minute_conflict_reason():
    route = router().route(
        biases(**{"5m": "BEARISH"}),
        "CALL",
        "0DTE",
        "confirmed_15m",
        now=datetime(2026, 12, 3, 10, 0, tzinfo=NEW_YORK),
    )

    assert route.status == "WATCH"
    assert route.reason == "CONFLICT_5M_BIAS"


def test_contract_dte_maps_only_to_the_four_defined_v27_buckets():
    assert [bucket_for_dte(dte) for dte in (0, 1, 3, 7, 20, 35)] == [
        "0DTE", "1-Day", "1-Week", "1-Week", "1-Month", "1-Month"
    ]
    assert all(bucket_for_dte(dte) is None for dte in (2, 8, 19, 36))


def test_contract_route_uses_its_dte_and_blocks_unmapped_expiries():
    mapped = route_contract(
        router(), biases(), "CALL", 1, "confirmed_15m", score=90, regime="TREND_UP"
    )
    unmapped = route_contract(
        router(), biases(), "CALL", 2, "confirmed_15m", score=90, regime="TREND_UP"
    )

    assert mapped.bucket == "1-Day"
    assert mapped.status == "ALLOW"
    assert unmapped.status == "BLOCK"
    assert unmapped.reason == "UNSUPPORTED_EXPIRY_DTE"


def test_0dte_cutoff_keeps_the_1430_close_eligible_and_blocks_later_times():
    bias_router = router()
    at_cutoff = bias_router.route(
        biases(),
        "CALL",
        "0DTE",
        "confirmed_15m",
        now=datetime(2026, 12, 3, 14, 30, tzinfo=NEW_YORK),
    )
    after_cutoff = bias_router.route(
        biases(),
        "CALL",
        "0DTE",
        "confirmed_15m",
        now=datetime(2026, 12, 3, 14, 30, 1, tzinfo=NEW_YORK),
    )

    assert at_cutoff.status == "ALLOW"
    assert after_cutoff.status == "BLOCK"
    assert after_cutoff.reason == "CUTOFF_0DTE_1430"


def test_neutral_daily_cutoff_is_not_guessed():
    route = router().route(
        biases(**{"1D": "NEUTRAL"}),
        "CALL",
        "1-Day",
        "confirmed_15m",
        score=100,
    )

    assert route.status == "WATCH"
    assert route.reason == "NEUTRAL_1D_SCORE_CUTOFF_UNRESOLVED"


def test_provisional_neutral_daily_floor_is_regime_specific_and_auditable():
    trend = router().route(
        biases(**{"1D": "NEUTRAL"}),
        "CALL",
        "1-Day",
        "confirmed_15m",
        score=80,
        regime="TREND_UP",
    )
    range_below_floor = router().route(
        biases(**{"1D": "NEUTRAL"}),
        "CALL",
        "1-Day",
        "confirmed_15m",
        score=84,
        regime="RANGE",
    )
    range_at_floor = router().route(
        biases(**{"1D": "NEUTRAL"}),
        "CALL",
        "1-Day",
        "confirmed_15m",
        score=85,
        regime="RANGE",
    )

    assert trend.status == "ALLOW"
    assert trend.score_floor_applied == 80
    assert range_below_floor.status == "WATCH"
    assert range_below_floor.score_floor_applied == 85
    assert range_at_floor.status == "ALLOW"
    assert range_at_floor.score_floor_applied == 85


def test_e3_opposing_daily_override_is_restricted_and_auditable():
    bias_router = router()
    state = biases(**{"1D": "BEARISH"})
    kwargs = {
        "biases": state,
        "direction": "CALL",
        "entry_mode": "confirmed_15m",
        "score": 85,
        "engine": "E3",
        "contract_gates_passed": True,
    }

    one_day = bias_router.route(bucket="1-Day", **kwargs)
    same_day = bias_router.route(
        bucket="0DTE",
        now=datetime(2026, 12, 3, 10, 0, tzinfo=NEW_YORK),
        **kwargs,
    )
    one_week = bias_router.route(bucket="1-Week", **kwargs)

    assert one_day.status == "ALLOW"
    assert one_day.override_applied == "E3_1D_REVERSAL_EXCEPTION"
    assert same_day.reason == "CONFLICT_1D_BIAS"
    assert one_week.reason == "CONFLICT_HTF_BIAS"


def test_e3_override_requires_minimum_score_and_contract_gate_success():
    state = biases(**{"1D": "BEARISH"})
    bias_router = router()

    low_score = bias_router.route(
        state, "CALL", "1-Day", "confirmed_15m", score=84, engine="E3", contract_gates_passed=True
    )
    failed_contract = bias_router.route(
        state, "CALL", "1-Day", "confirmed_15m", score=85, engine="E3", contract_gates_passed=False
    )

    assert low_score.reason == failed_contract.reason == "CONFLICT_1D_BIAS"


def test_missing_intraday_history_keeps_the_specific_fallback_reason():
    state = biases(**{"15m": "NEUTRAL"})
    state["15m"]["reason"] = "FALLBACK_MISSING_15M"

    route = router().route(state, "CALL", "1-Day", "confirmed_15m")

    assert route.status == "WATCH"
    assert route.reason == "FALLBACK_MISSING_15M"


def test_0dte_requires_a_timestamp_for_cutoff_enforcement():
    with pytest.raises(ValueError, match="now is required"):
        router().route(biases(), "CALL", "0DTE", "confirmed_15m")


def test_neutral_mandatory_intraday_bias_uses_conflict_code_and_detail():
    route = router().route(
        biases(**{"15m": "NEUTRAL"}),
        "CALL",
        "1-Day",
        "confirmed_15m",
    )

    assert route.status == "WATCH"
    assert route.reason == "CONFLICT_INTRADAY_BIAS"
    assert route.detail == "neutral 15m bias"


def test_monthly_bucket_requires_weekly_alignment_even_when_monthly_aligns():
    route = router().route(
        biases(**{"1W": "NEUTRAL"}),
        "CALL",
        "1-Month",
        "confirmed_15m",
    )

    assert route.status == "WATCH"
    assert route.reason == "CONFLICT_HTF_BIAS"
