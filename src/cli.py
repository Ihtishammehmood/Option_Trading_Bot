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
             set_: list[str] = typer.Option([], "--set", help="override, e.g. --set strategy.entry.minimum_adx=25")):
    """Run a backtest; writes a NEW run folder (never overwrites) with all CSV logs + performance report."""
    from src.backtesting.cerebro import apply_overrides, run_backtest
    cfg = load_config(config_dir)
    ov = _parse_sets(set_)
    if capital:
        ov["backtest.initial_capital"] = capital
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


# ======================================================================= PHASE 2 (live, alerts only)
def _live_cfg(config_dir, no_telegram=False):
    cfg = load_config(config_dir)
    if no_telegram:
        cfg = cfg.model_copy(update={"live": cfg.live.model_copy(update={"telegram_enabled": False})})
    return cfg


@app.command("live-check")
def live_check(config_dir: str = "config", send_test: bool = typer.Option(False, help="Also send a test message to Telegram")):
    """Verify connectivity + entitlements: IBKR, ThetaData (real response columns), yfinance, Telegram. Prints no secrets."""
    import asyncio
    from src.core.env import load_env_file
    from src.live.bootstrap import build_runtime
    from src.monitoring.logging_setup import setup_logging
    cfg = _live_cfg(config_dir); load_env_file(); setup_logging(cfg.live.log_dir, "WARNING")
    rt = build_runtime(cfg)

    async def go():
        rows = []
        try:
            await rt.providers.ibkr.connect(); b = await rt.providers.ibkr.get_underlying_bars("SPY", 15)
            rows.append(("IBKR connect + SPY 1m bars", "PASS" if len(b) else "FAIL: connected but no bars (market closed or no data subscription?)", f"{len(b)} bars"))
            o = await rt.providers.ibkr.get_underlying_last("SPY"); rows.append(("IBKR last price", "PASS" if o.price else "FAIL", f"{o.price} @ {o.source_timestamp}"))
        except Exception as e:
            rows.append(("IBKR", f"FAIL: {e}", ""))
        try:
            await rt.providers.theta.connect(); ch = await rt.providers.theta.get_option_chain("SPY")
            rows.append(("ThetaData chain (SPY)", "PASS" if len(ch) else "FAIL: empty (market closed / entitlement?)", f"{len(ch)} contracts"))
            if len(ch):
                miss = [c for c in ("bid", "ask", "delta", "implied_volatility", "open_interest", "volume") if ch[c].isna().all()]
                rows.append(("ThetaData fields", "PASS" if not miss else f"WARN: no data for {miss} (entitlement?)", f"columns={list(ch.columns)[:8]}..."))
                age = (pd.Timestamp.now(tz='America/New_York').tz_localize(None) - ch["quote_timestamp"]).dt.total_seconds().median()
                rows.append(("ThetaData quote age (median s)", "PASS" if age <= 30 else "WARN: old quotes", f"{age:.1f}s"))
        except Exception as e:
            rows.append(("ThetaData", f"FAIL: {e}", ""))
        th = rt.providers.theta
        try:
            h = await th.get_history_bars_1m("SPY", (pd.Timestamp.now() - pd.Timedelta(days=7)).date(), (pd.Timestamp.now() - pd.Timedelta(days=1)).date())
            rows.append(("ThetaData 1m stock history (SPY, 6d)", "PASS" if len(h) else "FAIL: empty (stock subscription / weekend?)", f"{len(h)} bars, venue={cfg.live.theta.history_venue}"))
        except Exception as e:
            rows.append(("ThetaData 1m stock history", f"FAIL: {e}", "history will fall back to IBKR (slow, paced)"))
        for label, fn in (("ThetaData calendar (year)", lambda: th.get_calendar_year(pd.Timestamp.now().year)), ("ThetaData open_today", th.get_open_today),
                          ("ThetaData risk-free rate", th.get_risk_free_rate),
                          ("ThetaData dividends (AAPL)", lambda: th.get_dividends("AAPL", pd.Timestamp.now() - pd.Timedelta(days=365), pd.Timestamp.now()))):
            try:
                v = await fn(); ok = (len(v) > 0) if hasattr(v, "__len__") else v is not None
                rows.append((label, "PASS" if ok else "WARN: empty/unparsed - rule-based fallback will be used", str(v)[:70].replace("\n", " ")))
            except Exception as e:
                rows.append((label, f"WARN: {e}", "fallback in use"))
        try:
            s = await rt.providers.ibkr.get_account_snapshot()
            rows.append(("IBKR account (read-only)", "PASS" if s["net_liquidation"] else "WARN: no NetLiquidation", f"{s['account']} equity={s['net_liquidation']} option_positions={len(s['positions'])}"))
        except Exception as e:
            rows.append(("IBKR account", f"WARN: {e}", "configured account_equity + reported positions will be used"))
        try:
            ed = await rt.providers.ibkr.get_earnings_dates("AAPL", 7); rows.append(("IBKR WSH earnings (AAPL, 7d)", "PASS", str(ed)))
        except Exception as e:
            rows.append(("IBKR WSH earnings", f"WARN: {e}", "earnings NOT checked; use config/events.yaml for manual blackouts"))
        try:
            d = await rt.providers.yf.get_daily_bars("SPY", 10); rows.append(("yfinance daily SPY", "PASS" if len(d) else "FAIL", f"{len(d)} rows"))
        except Exception as e:
            rows.append(("yfinance", f"FAIL: {e}", ""))
        rows.append(("Telegram credentials", "PASS" if rt.telegram.configured else "FAIL: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID", ""))
        if send_test and rt.telegram.configured:
            r = await rt.telegram.send("✅ Options bot connectivity test (alerts only; no orders are ever placed)")
            rows.append(("Telegram test message", "PASS" if r.ok else f"FAIL: {r.error}", ""))
        for p in (rt.providers.ibkr, rt.providers.theta):
            try: await p.disconnect()
            except Exception: pass
        return rows
    for name, status, detail in asyncio.run(go()):
        typer.echo(f"{name:38s} {status:60s} {detail}")


@app.command("live-warmup")
def live_warmup(config_dir: str = "config", offline_history: str = typer.Option(None, help="OPTIONAL extra history folder; not required")):
    """Build 1m history from ThetaData/IBKR and report per-symbol readiness (no offline files needed)."""
    import asyncio
    from src.core.env import load_env_file
    from src.live.bootstrap import build_runtime
    from src.monitoring.logging_setup import setup_logging
    cfg = _live_cfg(config_dir)
    if offline_history:
        cfg = cfg.model_copy(update={"live": cfg.live.model_copy(update={"offline_history_root": offline_history})})
    load_env_file(); setup_logging(cfg.live.log_dir, "WARNING")
    rt = build_runtime(cfg)
    async def go():
        for p in (rt.providers.ibkr, rt.providers.theta):
            try: await p.connect(); rt.runner.health.provider_ok(p.name, rt.runner.clock())
            except Exception as e: typer.echo(f"{p.name} unavailable: {e}")
        await rt.runner._daily_refresh(rt.runner.clock())
        return await rt.runner.warm_up()
    w = asyncio.run(go())
    typer.echo(pd.DataFrame(w).T[["rows", "last_bar_end", "indicators_ready", "blocked", "notes"]].to_string())
    typer.echo(f"\nrisk-free rate from ThetaData: {rt.runner.rate}   earnings source: {rt.state.get_kv('earnings_source')}")


@app.command("live-run")
def live_run(config_dir: str = "config", offline_history: str = typer.Option(None, help="OPTIONAL extra history folder; not required"),
             no_telegram: bool = typer.Option(False, help="Shadow mode: record signals in SQLite/logs but do not queue Telegram")):
    """Run the live signal bot (ALERTS ONLY). Ctrl+C shuts down gracefully; pending alerts survive restarts."""
    import asyncio, signal
    from src.live.bootstrap import build_runtime
    from src.monitoring.logging_setup import setup_logging
    cfg = _live_cfg(config_dir, no_telegram)
    if offline_history:
        cfg = cfg.model_copy(update={"live": cfg.live.model_copy(update={"offline_history_root": offline_history})})
    setup_logging(cfg.live.log_dir, cfg.live.log_level)
    rt = build_runtime(cfg)
    if not rt.telegram.configured and cfg.live.telegram_enabled:
        typer.echo("WARNING: Telegram is enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set - alerts will fail and be retried/logged.")
    async def main():
        stop = asyncio.Event()
        try:
            loop = asyncio.get_running_loop()
            for s in (signal.SIGINT, signal.SIGTERM): loop.add_signal_handler(s, stop.set)
        except (NotImplementedError, RuntimeError):
            pass                                                              # Windows: KeyboardInterrupt path below
        info = await rt.runner.startup()
        typer.echo(f"Started. state={info['state']} recovery={info['recovery']}")
        try:
            await rt.runner.run_forever(stop)
        finally:
            await rt.runner.shutdown("interrupted" if not stop.is_set() else "stop requested")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass


@app.command("signals")
def signals_cmd(limit: int = 20, config_dir: str = "config"):
    """List recent signals and their status/delivery from SQLite."""
    from src.live.state_manager import StateManager
    cfg = load_config(config_dir); s = StateManager(cfg.live.db_path)
    rows = s.db.execute("SELECT signal_id, created_at, symbol, signal_type, contract_id, status, invalidation_reason FROM signals ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    typer.echo(pd.DataFrame([dict(r) for r in rows]).to_string() if rows else "No signals yet")


@app.command("queue")
def queue_cmd(config_dir: str = "config", limit: int = 30):
    """Show Telegram notification queue state (QUEUED/SENDING/DELIVERED/FAILED/EXPIRED/INVALIDATED)."""
    from src.live.state_manager import StateManager
    cfg = load_config(config_dir); s = StateManager(cfg.live.db_path)
    rows = s.db.execute("SELECT notif_id, kind, signal_id, status, attempts, next_attempt_at, last_error FROM notifications ORDER BY notif_id DESC LIMIT ?", (limit,)).fetchall()
    typer.echo(pd.DataFrame([dict(r) for r in rows]).to_string() if rows else "Queue empty")


@app.command("send-test")
def send_test(text: str = "Options bot test message (alerts only)"):
    """Send one test message to the configured Telegram chat."""
    import asyncio
    from src.core.env import load_env_file
    from src.notifications.telegram import TelegramClient
    load_env_file(); r = asyncio.run(TelegramClient().send(text, parse_mode=None))
    typer.echo("sent, message_id=" + str(r.message_id) if r.ok else f"FAILED: {r.error}")


@app.command("report-position")
def report_position(symbol: str, contract: str, qty: int, price: float, signal_id: str = typer.Option(None), multiplier: int = 100,
                    config_dir: str = "config"):
    """Tell the bot about a position YOU opened (the bot never trades). Feeds confirmed-exposure risk limits."""
    from src.live.state_manager import StateManager
    cfg = load_config(config_dir); s = StateManager(cfg.live.db_path)
    typer.echo(f"recorded position id={s.open_manual(symbol, contract, qty, price, multiplier, pd.Timestamp.now(tz='UTC'), signal_id)}")


@app.command("report-close")
def report_close(position_id: int, price: float, config_dir: str = "config"):
    """Report that you closed a position; realised P&L feeds daily/weekly loss lockouts."""
    from src.live.state_manager import StateManager
    cfg = load_config(config_dir); s = StateManager(cfg.live.db_path)
    pnl = s.close_manual(position_id, price, pd.Timestamp.now(tz="UTC"))
    typer.echo("no such open position" if pnl is None else f"closed. realised P&L = {pnl:,.2f}")


if __name__ == "__main__":
    app()
