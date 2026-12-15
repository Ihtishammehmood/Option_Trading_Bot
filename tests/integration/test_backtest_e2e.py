import pandas as pd, pytest
from pathlib import Path
from tests.fixtures.synth import make_dataset
from src.core.config import load_config
from src.backtesting.cerebro import run_backtest, apply_overrides
from src.backtesting.csv_logger import SCHEMAS

@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = tmp_path_factory.mktemp("data"); make_dataset(str(root))
    out = tmp_path_factory.mktemp("out")
    cfg = apply_overrides(load_config(), {"backtest.initial_capital": 1_000_000, "risk.maximum_option_loss_percentage": 0.05,
                                          "risk.trail_atr_multiple": 0.5})
    return dict(root=str(root), out=str(out), cfg=cfg)

@pytest.fixture(scope="module")
def run1(world):
    return run_backtest(world["cfg"], ["AAPL"], data_root=world["root"], out_parent=world["out"])

def rd(d, n): return pd.read_csv(Path(d) / f"{n}.csv")

def test_all_required_outputs_with_schemas(run1):
    for name, cols in SCHEMAS.items():
        assert list(pd.read_csv(run1 / f"{name}.csv", nrows=0).columns) == cols
    for f in ("run_metadata.json", "performance_summary.csv", "report.md", "ticker_performance.csv"):
        assert (run1 / f).exists()

def test_runs_never_overwrite(world, run1):
    d2 = run_backtest(world["cfg"], ["AAPL"], "2025-02-05", "2025-02-07", world["root"], world["out"])
    assert d2 != run1 and run1.exists()

def test_accounting_identity_and_quantity_conservation(run1):
    eq, o, t = rd(run1, "equity_curve"), rd(run1, "orders"), rd(run1, "trades")
    assert (eq.portfolio_equity - 1_000_000 - eq.realized_pnl - eq.unrealized_pnl).abs().max() < 1e-4
    f = o[o.execution_status == "FILLED"]
    g = f.groupby(["signal_id", "side"]).quantity.sum().unstack()
    assert (g.BUY == g.SELL).all()
    assert abs(t.commission.sum() - f.commission.sum()) < 1e-6
    assert abs(eq.cumulative_pnl.iloc[-1] - t.net_pnl.sum()) < 0.05          # all positions closed at end

def test_signals_are_not_trades(run1):
    s, t, o = rd(run1, "signals"), rd(run1, "trades"), rd(run1, "orders")
    assert len(s) > len(t) > 0                                              # rejected signals exist but are not performance
    assert set(t.signal_id) <= set(s[s.signal_status == "APPROVED"].signal_id)
    assert set(t.signal_id) <= set(o[o.execution_status == "FILLED"].signal_id)

def test_rejections_and_risk_events_are_recorded(run1):
    r = rd(run1, "rejected_signals")
    assert {"entry_rules", "risk_management"} <= set(r.rejection_stage) or "entry_rules" in set(r.rejection_stage)
    assert (r.rejection_reason.fillna("") != "").all()
    assert len(rd(run1, "risk_events")) > 0

def test_no_overnight_and_fills_after_signal(run1):
    t, s, o = rd(run1, "trades"), rd(run1, "signals"), rd(run1, "orders")
    assert (pd.to_datetime(t.entry_timestamp).dt.date == pd.to_datetime(t.exit_timestamp).dt.date).all()
    sig_ts = s.set_index("signal_id").timestamp
    first = t.set_index("signal_id").entry_timestamp
    assert (pd.to_datetime(first) > pd.to_datetime(sig_ts.reindex(first.index))).all()   # entry strictly after signal bar close

def test_greeks_labelled_as_estimates_and_quotes_unavailable(run1):
    s = rd(run1, "signals")
    assert s.greeks_method.str.startswith("ESTIMATE").all() and (s.option_bid == "UNAVAILABLE").all()
    assert s.delta.abs().between(0.45, 0.65).all()

def test_position_limits_respected(run1):
    t = rd(run1, "trades"); t["a"], t["b"] = pd.to_datetime(t.entry_timestamp), pd.to_datetime(t.exit_timestamp)
    for _, r in t.iterrows():
        overlap = t[(t.a < r.b) & (t.b > r.a)]
        assert len(overlap) <= 1                                           # max 1 position per underlying

def test_reproducible(world, run1):
    d2 = run_backtest(world["cfg"], ["AAPL"], data_root=world["root"], out_parent=world["out"])
    for n in ("trades", "signals", "orders", "equity_curve"):
        pd.testing.assert_frame_equal(rd(run1, n), rd(d2, n))

def test_no_lookahead_prefix_invariance(world, run1):
    cut = "2025-02-13"
    d2 = run_backtest(world["cfg"], ["AAPL"], end=cut, data_root=world["root"], out_parent=world["out"])
    for n, col in (("signals", "timestamp"), ("orders", "timestamp")):
        a, b = rd(run1, n), rd(d2, n)
        a, b = a[pd.to_datetime(a[col]) < cut], b[pd.to_datetime(b[col]) < cut]
        pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))
    a, b = rd(run1, "trades"), rd(d2, "trades")
    a, b = a[pd.to_datetime(a.exit_timestamp) < cut], b[pd.to_datetime(b.exit_timestamp) < cut]
    pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True))

def test_prepared_partitions_give_identical_results(world, run1):
    from src.options.chain import prepare_options
    prepare_options(world["cfg"], "AAPL", world["root"], processed=Path(world["out"]) / "processed")
    cfg = apply_overrides(world["cfg"], {"backtest.processed_dir": str(Path(world["out"]) / "processed")})
    d = run_backtest(cfg, ["AAPL"], data_root=world["root"], out_parent=world["out"])
    pd.testing.assert_frame_equal(rd(run1, "trades"), rd(d, "trades"))

def test_missing_symbol_reported_not_silent(world):
    d = run_backtest(world["cfg"], ["AAPL", "NVDA"], "2025-02-05", "2025-02-07", world["root"], world["out"])
    q = rd(d, "data_quality")
    assert q.issue.str.startswith("underlying_unavailable").any() and (q.symbol == "NVDA").any()
