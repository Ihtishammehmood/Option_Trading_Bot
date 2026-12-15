import numpy as np, pandas as pd
from src.core.config import load_config, ExecutionConfig
from src.core.timestamps import et_naive_to_utc
from src.options.chain import OptionDay
from src.backtesting.execution import try_fill
from src.backtesting.reports import portfolio_metrics, trade_stats
from src.backtesting.cerebro import apply_overrides

EX = ExecutionConfig()

def day_with(bars):
    rows = [dict(trade_date=pd.Timestamp("2025-03-03").date(), ts_et=pd.Timestamp(ts), contract_id="C", expiration=pd.Timestamp("2025-03-21").date(),
                 strike=100., right="C", volume=v, high=h, low=l, vwap=vw, count=3, close=c, open=o) for ts, o, h, l, c, vw, v in bars]
    q = []; return OptionDay(pd.DataFrame(rows), "start", q), q

def test_fill_is_first_bar_after_decision_never_before():
    d, _ = day_with([("2025-03-03 09:59", 1, 1, 1, 1.0, 1.00, 5),      # ends 10:00  -> NOT eligible (known before decision)
                     ("2025-03-03 10:00", 2, 2, 2, 2.0, 2.00, 5),      # ends 10:01  -> first eligible
                     ("2025-03-03 10:01", 3, 3, 3, 3.0, 3.00, 5)])
    f = try_fill(d, "C", "BUY", pd.Timestamp("2025-03-03 10:00"), pd.Timestamp("2025-03-03 10:05"), EX)
    assert f.status == "FILLED" and f.basis_price == 2.0 and f.ts == pd.Timestamp("2025-03-03 10:01")
    assert abs(f.price - (2.0 + max(2.0 * .03, .02))) < 1e-9                # slippage added on buys
    s = try_fill(d, "C", "SELL", pd.Timestamp("2025-03-03 10:00"), pd.Timestamp("2025-03-03 10:05"), EX)
    assert s.price < s.basis_price                                          # and subtracted on sells

def test_no_fill_without_trades_in_window_and_future_bars_ignored():
    d, _ = day_with([("2025-03-03 10:30", 2, 2, 2, 2.0, 2.0, 5)])
    assert try_fill(d, "C", "BUY", pd.Timestamp("2025-03-03 10:00"), pd.Timestamp("2025-03-03 10:05"), EX).status == "NO_FILL"

def test_duplicate_and_invalid_option_bars_are_logged_not_silently_dropped():
    d, q = day_with([("2025-03-03 10:00", 1, 1, 1, 1.0, 1.0, 5), ("2025-03-03 10:00", 1, 1, 1, 1.1, 1.0, 5),
                     ("2025-03-03 10:01", 1, 1, 2, 0.0, 1.0, 5)])
    kinds = {r["issue"] for r in q}
    assert {"duplicate_option_bar", "invalid_option_bar"} <= kinds

def test_dst_transitions():
    s = pd.Series(pd.to_datetime(["2025-03-07 09:30", "2025-03-10 09:30", "2025-10-31 09:30", "2025-11-03 09:30"]))
    u = et_naive_to_utc(s)
    assert [x.hour for x in u] == [14, 13, 13, 14]                      # EST=UTC-5, EDT=UTC-4

def test_nonexistent_dst_time_becomes_nat_not_guess():
    assert et_naive_to_utc(pd.Series(pd.to_datetime(["2025-03-09 02:30"]))).isna().all()

def test_trade_stats_and_metrics():
    t = pd.DataFrame({"net_pnl": [100., -50., 150.], "r_multiple": [1., -.5, 1.5], "commission": [1, 1, 1], "slippage": [2, 2, 2],
                      "holding_period": ["0 days 01:00:00"] * 3})
    s = trade_stats(t)
    assert s["trades"] == 3 and abs(s["profit_factor"] - 5.0) < 1e-9 and abs(s["win_rate"] - 2 / 3) < 1e-9 and s["expectancy"] == 200 / 3
    eq = pd.DataFrame({"timestamp": pd.date_range("2025-01-01", periods=3, freq="D"), "portfolio_equity": [1000., 1100., 1050.],
                       "drawdown": [0, 0, 50.], "drawdown_percentage": [0, 0, 4.5454], "open_positions": [0, 1, 0]})
    m = portfolio_metrics(t, eq, 1000.)
    assert m["final_equity"] == 1050 and m["max_drawdown"] == 50 and abs(m["exposure_pct"] - 100 / 3) < 1e-6

def test_override_validation():
    c = apply_overrides(load_config(), {"strategy.entry.minimum_adx": 30})
    assert c.strategy.entry.minimum_adx == 30
    try:
        apply_overrides(load_config(), {"options.minimum_dte": 99}); assert False
    except Exception:
        pass
