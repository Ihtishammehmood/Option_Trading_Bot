import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import conftest  # noqa: F401
import pandas as pd

from analysis.direction import DirectionGate
from signals.scoring import Scorer


class DirectionConfig:
    def int(self, section, key):
        return {
            "min_agree": 3,
            "max_oppose": 1,
            "min_confirmations": 1,
        }[key]

    def float(self, section, key):
        assert key == "rvol_threshold"
        return 1.2

    def list(self, section, key):
        assert key == "confirm_axes"
        return ["momentum", "volume", "vwap"]

    def bool(self, section, key):
        assert key == "flow_confirms"
        return True


def test_direction_eligibility_ignores_4h_and_vwap_and_uses_15m_momentum():
    gate = DirectionGate(DirectionConfig())
    setup = SimpleNamespace(
        primary=SimpleNamespace(name="breakout"),
        reversal=False,
    )
    context = SimpleNamespace(
        biases={"1D": SimpleNamespace(state="BEARISH")},
        daily=pd.DataFrame({"close": [100.0]}),
        m5=pd.DataFrame({"close": [101.0]}),
        m15i=SimpleNamespace(
            rsi=pd.Series([48.0, 49.0, 52.0]),
            macd_hist=pd.Series([0.0, 0.05, 0.1]),
        ),
        rvol=2.0,
    )
    setups = {"CALL": setup, "PUT": None}
    regime = SimpleNamespace(label="TREND_DOWN", bias=-1)

    result = gate.decide(context, setups, regime)

    assert gate.confirm_axes == ["momentum", "volume"]
    assert result.direction == "CALL"
    assert result.axes["trend"][0] == -1
    assert result.axes["momentum"][0] == 1
    assert "vwap" not in result.axes


def test_pipeline_drops_legacy_4h_detections_before_consolidation():
    from signals.pipeline import Pipeline

    daily = SimpleNamespace(tf="1d")
    hourly = SimpleNamespace(tf="1h")
    legacy = SimpleNamespace(tf="4h")

    assert Pipeline._active_detections([daily, hourly, legacy]) == [daily, hourly]


def test_v27_score_floors_are_regime_specific_and_unknown_regimes_fail_closed():
    from signals.pipeline import Pipeline

    assert Pipeline._v27_score_floor("TREND_UP") == 80
    assert Pipeline._v27_score_floor("EXPANSION") == 80
    assert Pipeline._v27_score_floor("RANGE") == 85
    assert Pipeline._v27_score_floor("EVENT") == 85
    assert Pipeline._v27_score_floor("MIXED") is None


def make_scorer():
    scorer = Scorer.__new__(Scorer)
    scorer.w = {
        "trend": 17.65, "setup": 17.65, "trigger": 11.76, "volume": 11.76,
        "flow": 17.65, "unusual": 11.76, "liquidity": 5.88, "market": 5.89, "event": 0.0,
    }
    scorer.sub = {
        "trend_daily": 0.35, "trend_structure": 0.20, "trend_rs": 0.20,
        "trend_daily_support": 0.20, "setup_best": 0.80, "setup_confluence": 0.20,
        "trigger_close": 0.50, "trigger_candle": 0.20, "volume_rvol": 0.60,
        "volume_continuity": 0.40, "rvol_full": 1.0, "flow_side": 0.50,
        "flow_sweeps": 0.20, "flow_trades": 0.15, "flow_premium": 0.15,
        "unusual_voloi": 0.40, "unusual_expansion": 0.35, "unusual_multistrike": 0.25,
        "liq_spread": 0.50, "liq_oi": 0.20, "liq_volume": 0.20, "liq_nbbo": 0.10,
        "market_not_hostile": 1.0, "event_clear": 0.60, "event_fit": 0.40,
    }
    scorer.pen = {"conflict": 10.0, "event": 0.0, "spread_soft": 5.0}
    scorer.grades = [("A+", 90.0), ("A", 85.0), ("B+", 80.0), ("B", 75.0), ("C", 60.0)]
    scorer.min_oi = 250
    scorer.spread_exc = 0.08
    scorer.spread_max = 0.15
    scorer.flow_p = {"min_premium_usd": 1000.0, "doubled_vs_avg": 2.0, "multi_strike_min": 3.0}
    scorer.selector = SimpleNamespace(
        prefer={"15m": ["short_momentum"], "1h": ["short_momentum"]},
        gates=SimpleNamespace(required_volume=lambda _trade_type: 50),
    )
    scorer.flow_as_bonus = False
    scorer.confirm_tf = "15m"
    scorer.setup_conflict = False
    return scorer


def test_score_is_invariant_to_vwap_vote_and_needs_no_4h_context():
    scorer = make_scorer()
    setup = SimpleNamespace(
        direction="CALL",
        setup_tf="15m",
        engines={"E1"},
        score=1.0,
        primary=SimpleNamespace(name="breakout"),
        context=[],
        conflict=False,
    )
    context = SimpleNamespace(
        d=SimpleNamespace(
            ema20=pd.Series([100.0]),
            sma50=pd.Series([105.0]),
            sma200=pd.Series([100.0]),
        ),
        biases={"1D": SimpleNamespace(state="BULLISH")},
        info=SimpleNamespace(kind="STK"),
        m15=pd.DataFrame([{"high": 102.0, "low": 99.0, "close": 101.5}]),
        rvol=1.0,
        daily=pd.DataFrame({"close": [100.0]}),
        forming_daily=None,
        price=101.0,
        vol_continuity=0.5,
    )
    contract = {"bid": 1.0, "ask": 1.05, "open_interest": 300, "volume": 60}
    regime = SimpleNamespace(label="TREND_UP")
    flow = SimpleNamespace(
        side_share=None, bias=0, sweeps=0, trades=0, side_premium=0.0, conflict=False, notes=[],
        voloi_contracts=0, vol_vs_avg=None, multistrike=0,
    )
    baseline_axes = {"volume": (1, "volume"), "market": (1, "market")}
    against_vwap_axes = dict(baseline_axes, vwap=(-1, "opposing VWAP"))

    baseline = scorer.score(
        context, setup, SimpleNamespace(axes=baseline_axes), regime, contract,
        "short_momentum", flow, True, False,
    )
    with_legacy_vwap = scorer.score(
        context, setup, SimpleNamespace(axes=against_vwap_axes), regime, contract,
        "short_momentum", flow, True, False,
    )

    assert baseline.total == with_legacy_vwap.total
    assert 0.0 <= baseline.total <= 100.0
    assert "4h" not in baseline.axes["trend"][1].lower()
    assert "vwap" not in baseline.axes["trigger"][1].lower()


def test_closed_bar_signal_trigger_does_not_require_vwap():
    from signals.state import SignalManager

    now = datetime(2026, 12, 3, 10, 3, tzinfo=timezone(timedelta(hours=-4)))
    bar_start = now.replace(minute=0)

    class Bars:
        def get(self, _symbol, timeframe):
            if timeframe == "5m":
                return pd.DataFrame(
                    [{"open": 100.0, "high": 101.5, "low": 99.5, "close": 101.0, "volume": 10}],
                    index=[bar_start],
                )
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"],
                                index=pd.DatetimeIndex([], tz=bar_start.tzinfo))

    manager = SignalManager.__new__(SignalManager)
    manager.bars = Bars()
    manager.trigger_tf = "5m"
    manager.stop_tf = "15m"
    manager.zero_stop_tf = "5m"
    transitions = []
    manager._set = lambda sig, new_state, note, **fields: transitions.append((new_state, note, fields))

    async def follow(_sig, _template, _extra):
        return None

    manager._follow = follow
    signal = {
        "id": "test", "symbol": "AAPL", "direction": "CALL", "created_ts": int(bar_start.timestamp()),
        "state": "SENT", "trigger_level": 100.0, "valid_until": int((now + timedelta(minutes=10)).timestamp()),
        "invalidation": 95.0, "trade_type": "zero_dte",
    }

    asyncio.run(manager._advance(signal, now, int(now.timestamp()), quotes=False))

    assert transitions and transitions[0][0] == "ACTIVE"


def test_selector_does_not_prefer_atm_or_itm_over_a_more_liquid_otm_contract():
    from options.selection import Selector

    selector = Selector.__new__(Selector)
    selector.rank_top = 10
    selector.keep = 3
    atm = {"strike": 100.0, "expiration": "20261203", "right": "C", "bid": 1.0, "ask": 1.2,
           "open_interest": 300, "volume": 50}
    otm = {"strike": 110.0, "expiration": "20261203", "right": "C", "bid": 1.0, "ask": 1.05,
           "open_interest": 300, "volume": 50}

    ranked = selector._rank([atm, otm])

    assert ranked[0] is otm


def test_v27_selection_excludes_dte_values_outside_defined_buckets():
    from options.selection import Selector
    from options.tiers import TierRules

    class PassingGates:
        def contract(self, row, direction, trade_type, band, ib_price):
            return True, False, []

    selector = Selector.__new__(Selector)
    selector.gates = PassingGates()
    selector.bands = {"short_momentum": (1, 7, 0.45, 0.65)}
    selector.enabled = ["short_momentum"]
    selector.zero_roots = {"*"}
    selector.zero_last_new = (14, 30)
    selector.rank_top = 10
    selector.keep = 10
    selector.tier_rules = TierRules(0.20, 0.40, 0.60, {"ITM": 0.30, "ATM": 0.40, "OTM": 0.50})
    rows = {
        row["dte"]: row for row in [
            {"right": "C", "dte": 1, "delta": 0.55, "expiration": "20261204", "bid": 1.0, "ask": 1.05,
             "open_interest": 300, "volume": 50},
            {"right": "C", "dte": 2, "delta": 0.55, "expiration": "20261205", "bid": 1.0, "ask": 1.05,
             "open_interest": 300, "volume": 50},
            {"right": "C", "dte": 3, "delta": 0.55, "expiration": "20261206", "bid": 1.0, "ask": 1.05,
             "open_interest": 300, "volume": 50},
        ]
    }

    _trade_type, selected, _funnel, _rejections = selector.select(
        rows, "CALL", "15m", "AAPL", 100.0, only="short_momentum", v27_eligible_only=True
    )

    assert {row["dte"] for row in selected} == {1, 3}
