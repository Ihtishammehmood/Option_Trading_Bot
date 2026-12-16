"""CLI: python -m src.cli <command>"""
from __future__ import annotations
from pathlib import Path
import pandas as pd
import typer
from src.core.config import load_config
from src.data import data_quality as dq
from src.data.normalization import dataset_paths

app = typer.Typer(add_completion=False, help="Options trading bot")


@app.command("inspect-data")
def inspect_data(symbols: str = typer.Option("", help="Comma list; default = whole universe"),
                 data_root: str = typer.Option(None), config_dir: str = "config",
                 out_dir: str = "outputs/reports"):
    """Inspect offline parquet files; writes dataset_inspection.csv/.md and sufficiency_assessment.csv."""
    cfg = load_config(config_dir)
    syms = [s for s in symbols.split(",") if s] or cfg.symbols
    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    rows, extras = [], []
    for sym in syms:
        p = dataset_paths(cfg, sym, data_root)
        if not all(v.exists() for v in p.values()):
            missing = [k for k, v in p.items() if not v.exists()]
            rows.append({"file": f"{sym}: MISSING {missing}", "data_quality": "NOT FOUND"})
            continue
        u = dq.inspect_file(p["underlying"], ["ts_utc"])
        o = dq.inspect_file(p["option_volume"], ["ts_utc", "contract_id"], contract_col="contract_id", symbol_col="symbol")
        c = dq.inspect_file(p["contracts"], ["contract_id"], ts_col="__none__", contract_col="contract_id", symbol_col="symbol")
        for r in (u, o, c):
            r["data_quality"] = "OK" if not r["duplicates"] and not r["missing_values"] else "REVIEW"
            rows.append(r)
        und = pd.read_parquet(p["underlying"])
        extras.append({"symbol": sym, **dq.check_bar_label(und),
                       "utc_mismatch_rows": dq.check_utc_consistency(und),
                       "underlying_issue_rows": len(dq.validate_underlying(und)),
                       "min_session_coverage_pct": dq.session_coverage(und)["coverage_pct"].min()})
    rep = pd.DataFrame(rows)
    rep.drop(columns=["null_by_column"], errors="ignore").to_csv(out / "dataset_inspection.csv", index=False)
    if extras:
        pd.DataFrame(extras).to_csv(out / "underlying_checks.csv", index=False)
    cols = ["contract_id", "symbol", "expiration", "strike", "right", "volume", "high", "low", "vwap", "count", "close", "open"]
    dq.sufficiency_assessment(cols).to_csv(out / "sufficiency_assessment.csv", index=False)
    typer.echo(rep.drop(columns=["null_by_column", "columns"], errors="ignore").to_string())
    if extras:
        typer.echo("\nUnderlying checks:\n" + pd.DataFrame(extras).to_string())
    typer.echo("\nSufficiency:\n" + dq.sufficiency_assessment(cols).to_string())
    typer.echo(f"\nReports written to {out}")


@app.command("validate-data")
def validate_data(symbol: str, data_root: str = typer.Option(None), config_dir: str = "config",
                  out_dir: str = "outputs/reports"):
    """Row-level validation of one symbol's underlying bars -> data_quality_<SYM>.csv."""
    cfg = load_config(config_dir)
    und = pd.read_parquet(dataset_paths(cfg, symbol, data_root)["underlying"])
    issues = dq.validate_underlying(und)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    issues.to_csv(Path(out_dir) / f"data_quality_{symbol}.csv", index=False)
    typer.echo(issues["issue"].value_counts().to_string() if len(issues) else "No row-level issues found")


def _parse_sets(sets: list[str]) -> dict:
    import yaml
    return {k: yaml.safe_load(v) for k, v in (s.split("=", 1) for s in sets)}


@app.command("prepare-data")
def prepare_data(symbols: str = typer.Option("", help="Comma list; default = universe"), data_root: str = typer.Option(None),
                 config_dir: str = "config"):
    """One-off: partition each symbol's option file by trade_date under data/processed (raw files untouched). Speeds backtests."""
    from src.options.chain import prepare_options
    cfg = load_config(config_dir)
    for s in [x for x in symbols.split(",") if x] or cfg.symbols:
        try:
            typer.echo(f"{s}: {prepare_options(cfg, s, data_root)}")
        except Exception as e:
            typer.echo(f"{s}: FAILED {type(e).__name__}: {e}")


@app.command("backtest")
def backtest(start: str = typer.Option(None), end: str = typer.Option(None), symbols: str = typer.Option(""),
             data_root: str = typer.Option(None), capital: float = typer.Option(None), config_dir: str = "config",
             regime_filter: bool = typer.Option(True, "--regime-filter/--no-regime-filter",
                                                help="Require SPY/QQQ market regime confirmation"),
             set_: list[str] = typer.Option([], "--set", help="override, e.g. --set strategy.entry.minimum_adx=25")):
    """Run a backtest; writes a NEW run folder (never overwrites) with all CSV logs + performance report."""
    from src.backtesting.cerebro import apply_overrides, run_backtest
    cfg = load_config(config_dir)
    ov = _parse_sets(set_)
    if capital:
        ov["backtest.initial_capital"] = capital
    if not regime_filter:
        ov["strategy.entry.regime_filter_enabled"] = False
    cfg = apply_overrides(cfg, ov)
    d = run_backtest(cfg, [s for s in symbols.split(",") if s] or None, start, end, data_root)
    typer.echo(f"Run complete: {d}")
    typer.echo((d / "performance_summary.csv").read_text())


@app.command("report")
def report(run_id: str = typer.Option(..., "--run-id"), config_dir: str = "config"):
    """Regenerate performance reports for an existing run from its CSV logs."""
    from src.backtesting.reports import generate_report
    cfg = load_config(config_dir)
    d = Path(cfg.backtest.output_dir) / run_id
    if not d.exists():
        raise typer.BadParameter(f"{d} not found")
    m = generate_report(d, cfg)
    typer.echo(f"Report written to {d / 'report.md'}")


@app.command("split-test")
def split_test_cmd(is_start: str, is_end: str, oos_start: str, oos_end: str, symbols: str = "", data_root: str = typer.Option(None),
                   config_dir: str = "config"):
    """Same parameters on in-sample and out-of-sample windows."""
    from src.backtesting.validation import split_test
    cfg = load_config(config_dir)
    typer.echo(split_test(cfg, [s for s in symbols.split(",") if s] or None, is_start, is_end, oos_start, oos_end, data_root).T.to_string())


@app.command("sensitivity")
def sensitivity_cmd(start: str, end: str, symbols: str = "", data_root: str = typer.Option(None), config_dir: str = "config"):
    """One-at-a-time sensitivity sweep over key thresholds (edit GRID in the command for other parameters)."""
    from src.backtesting.validation import sensitivity
    grid = {"strategy.entry.minimum_adx": [15, 25], "strategy.entry.minimum_rvol": [1.2, 2.0],
            "options.preferred_delta": [0.50, 0.60], "risk.maximum_option_loss_percentage": [0.2, 0.4],
            "execution.slippage_pct": [0.01, 0.05]}
    cfg = load_config(config_dir)
    typer.echo(sensitivity(cfg, [s for s in symbols.split(",") if s] or None, start, end, grid, data_root).to_string())


@app.command("walk-forward")
def walk_forward_cmd(start: str, end: str, train_months: int = 6, test_months: int = 2, symbols: str = "",
                     data_root: str = typer.Option(None), config_dir: str = "config"):
    """Rolling train/test: choose parameters on train windows only, evaluate on the next unseen test window."""
    from src.backtesting.validation import walk_forward
    grid = {"strategy.entry.minimum_adx": [20, 25], "strategy.entry.minimum_rvol": [1.5, 2.0]}
    cfg = load_config(config_dir)
    typer.echo(walk_forward(cfg, [s for s in symbols.split(",") if s] or None, start, end, train_months, test_months, grid, data_root).to_string())


if __name__ == "__main__":
    app()
