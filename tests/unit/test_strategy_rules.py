import numpy as np, pandas as pd
from src.core.config import load_config
from src.strategy.entry_rules import evaluate_entries
from src.strategy.market_regime import compute_regime

CFG = load_config()

def frame(n=3, **over):
    base = dict(bar_end=pd.date_range("2025-03-03 10:00", periods=n, freq="5min"), symbol="X", close=[100., 100., 102.][:n],
                pdh=101., pdl=95., or_high=np.nan, or_low=np.nan, ema9_15m=103., ema21_15m=101., ema50_15m=100., close_15m=102.,
                vwap=100.5, rsi=60., adx=25., atr=1., rvol=2.0, regime="BULLISH")
    base.update(over)
    return pd.DataFrame(base)

def test_valid_call_on_first_cross_only():
    f = frame(4, close=[100., 102., 103., 104.])
    ev = evaluate_entries(f, CFG)
    assert len(ev) == 1 and ev.iloc[0].valid and ev.iloc[0].direction == "BULLISH" and ev.iloc[0].entry_type == "PDH"

def test_rejection_reasons_in_order():
    f = frame(2, close=[100., 102.], regime="NEUTRAL")
    assert evaluate_entries(f, CFG).iloc[0].reason == "regime_not_bullish"
    assert evaluate_entries(frame(2, close=[100., 102.], rsi=45.), CFG).iloc[0].reason == "rsi_not_confirmed"
    assert evaluate_entries(frame(2, close=[100., 102.], adx=15.), CFG).iloc[0].reason == "adx_below_min"
    assert evaluate_entries(frame(2, close=[100., 102.], rvol=1.2), CFG).iloc[0].reason == "rvol_below_min"
    assert evaluate_entries(frame(2, close=[100., 102.], rvol=np.nan), CFG).iloc[0].reason == "rvol_unavailable"
    assert evaluate_entries(frame(2, close=[100., 102.], vwap=103.), CFG).iloc[0].reason == "vwap_not_confirmed"
    assert evaluate_entries(frame(2, close=[100., 102.], atr=np.nan), CFG).iloc[0].reason == "indicators_not_initialized"

def test_trend_gate_and_window():
    assert evaluate_entries(frame(2, close=[100., 102.], ema9_15m=100.5), CFG).iloc[0].reason == "equity_trend_not_bullish"
    late = frame(2, close=[100., 102.], bar_end=pd.date_range("2025-03-03 15:40", periods=2, freq="5min"))
    assert evaluate_entries(late, CFG).iloc[0].reason == "outside_entry_window"

def test_put_mirror():
    f = frame(2, close=[96., 94.], regime="BEARISH", ema9_15m=97., ema21_15m=99., ema50_15m=100., close_15m=94.,
              vwap=95., rsi=40.)
    ev = evaluate_entries(f, CFG)
    assert len(ev) == 1 and ev.iloc[0].valid and ev.iloc[0].direction == "BEARISH" and ev.iloc[0].breakout_level == 95.

def test_no_event_without_fresh_cross():
    assert evaluate_entries(frame(3, close=[102., 103., 104.]), CFG).empty

def test_regime_needs_both_and_neutral_on_disagreement():
    be = pd.date_range("2025-03-03 10:00", periods=3, freq="5min")
    def ref(c, e20, e50): return pd.DataFrame({"bar_end": be, "close_15m": c, "ema20_15m": e20, "ema50_15m": e50})
    bull, bear = ref(102., 101., 100.), ref(98., 99., 100.)
    assert (compute_regime(bull, bull) == "BULLISH").all()
    assert (compute_regime(bear, bear) == "BEARISH").all()
    assert (compute_regime(bull, bear) == "NEUTRAL").all()
    nan = ref(np.nan, np.nan, np.nan)
    assert (compute_regime(bull, nan) == "NEUTRAL").all()


def test_regime_filter_can_be_disabled():
    from src.backtesting.cerebro import apply_overrides
    cfg = apply_overrides(CFG, {"strategy.entry.regime_filter_enabled": False})
    f = frame(2, close=[100., 102.], regime="NEUTRAL")
    ev = evaluate_entries(f, cfg)
    assert len(ev) == 1 and ev.iloc[0].valid and ev.iloc[0].direction == "BULLISH"
