"""Performance analytics from the run's CSV logs (only EXECUTED trades; signals never count as trades)."""
from __future__ import annotations
from pathlib import Path
import numpy as np
import pandas as pd

ANNUALIZATION = 252   # daily returns of marked-to-market equity, rf = 0, sqrt(252)


def _pf(pnl: pd.Series) -> float:
    g, l = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    return float(g / l) if l > 0 else (np.inf if g > 0 else np.nan)


def trade_stats(t: pd.DataFrame) -> dict:
    if t.empty:
        return dict(trades=0, wins=0, losses=0, win_rate=np.nan, net_pnl=0.0, avg_win=np.nan, avg_loss=np.nan,
                    profit_factor=np.nan, expectancy=np.nan, avg_r=np.nan, commissions=0.0, slippage=0.0)
    p = t["net_pnl"]
    r = pd.to_numeric(t["r_multiple"], errors="coerce")
    return dict(trades=len(t), wins=int((p > 0).sum()), losses=int((p < 0).sum()), win_rate=float((p > 0).mean()),
                net_pnl=float(p.sum()), avg_win=float(p[p > 0].mean()) if (p > 0).any() else np.nan,
                avg_loss=float(p[p < 0].mean()) if (p < 0).any() else np.nan, profit_factor=_pf(p),
                expectancy=float(p.mean()), avg_r=float(r.mean()), commissions=float(t["commission"].sum()),
                slippage=float(t["slippage"].sum()))


def portfolio_metrics(trades: pd.DataFrame, eq: pd.DataFrame, initial: float) -> dict:
    m = trade_stats(trades)
    if eq.empty:
        return m
    eq = eq.copy(); eq["timestamp"] = pd.to_datetime(eq["timestamp"])
    final = float(eq["portfolio_equity"].iloc[-1])
    span_days = (eq["timestamp"].iloc[-1] - eq["timestamp"].iloc[0]).days
    daily = eq.groupby(eq["timestamp"].dt.date)["portfolio_equity"].last()
    daily = pd.concat([pd.Series([initial]), daily.reset_index(drop=True)])
    ret = daily.pct_change().dropna()
    dd = eq["drawdown"].max(); ddp = eq["drawdown_percentage"].max()
    sharpe = ret.mean() / ret.std(ddof=1) * np.sqrt(ANNUALIZATION) if len(ret) > 2 and ret.std(ddof=1) > 0 else np.nan
    dside = np.sqrt((np.minimum(ret, 0) ** 2).mean()) if len(ret) else np.nan
    sortino = ret.mean() / dside * np.sqrt(ANNUALIZATION) if dside and dside > 0 else np.nan
    hold = pd.to_timedelta(trades["holding_period"]).mean() if len(trades) else pd.NaT
    m.update(initial_capital=initial, final_equity=final, net_profit_equity=final - initial, total_return_pct=100 * (final / initial - 1),
             cagr_pct=(100 * ((final / initial) ** (365.0 / span_days) - 1) if span_days >= 365 and final > 0 else np.nan),
             max_drawdown=float(dd), max_drawdown_pct=float(ddp), sharpe=sharpe, sortino=sortino,
             avg_holding_period=str(hold), exposure_pct=100 * float((eq["open_positions"] > 0).mean()),
             days=len(ret), return_frequency="daily (last marked equity of each session)", annualization=f"sqrt({ANNUALIZATION}), rf=0")
    return m


def _bucket(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["dte_bucket"] = pd.cut(d["dte_at_entry"], [-1, 14, 21, 10_000], labels=["<=14d", "15-21d", "22d+"])
    d["delta_bucket"] = pd.cut(d["delta_at_entry"].abs(), [0, .5, .55, .6, 1.0], labels=["<=0.50", "0.50-0.55", "0.55-0.60", ">0.60"])
    ts = pd.to_datetime(d["entry_timestamp"])
    d["month"], d["year"] = ts.dt.strftime("%Y-%m"), ts.dt.year
    return d


BREAKDOWNS = {"ticker": "underlying_symbol", "instrument_type": "instrument_type", "option_type": "option_type",
              "expiration_bucket": "dte_bucket", "delta_bucket": "delta_bucket", "market_regime": "market_regime",
              "entry_type": "entry_type", "exit_reason": "exit_reason", "month": "month", "year": "year"}


def generate_report(run_dir: Path, cfg) -> dict:
    run_dir = Path(run_dir)
    trades = pd.read_csv(run_dir / "trades.csv")
    eq = pd.read_csv(run_dir / "equity_curve.csv")
    m = portfolio_metrics(trades, eq, cfg.backtest.initial_capital)
    pd.DataFrame({"metric": list(m), "value": list(m.values())}).to_csv(run_dir / "performance_summary.csv", index=False)
    if len(trades):
        b = _bucket(trades)
        for name, col in BREAKDOWNS.items():
            rows = [{name: k, **trade_stats(g)} for k, g in b.groupby(col, observed=True)]
            pd.DataFrame(rows).to_csv(run_dir / f"breakdown_{name}.csv", index=False)
        tk = []
        for s, g in trades.groupby("underlying_symbol"):
            tk.append({"ticker": s, **trade_stats(g)})
        pd.DataFrame(tk).to_csv(run_dir / "ticker_performance.csv", index=False)
    try:
        import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
        if len(eq):
            fig, ax = plt.subplots(figsize=(10, 4)); ax.plot(pd.to_datetime(eq["timestamp"]), eq["portfolio_equity"])
            ax.set_title("Marked-to-market equity"); ax.grid(alpha=.3); fig.tight_layout(); fig.savefig(run_dir / "equity_curve.png", dpi=110); plt.close(fig)
    except Exception:
        pass
    lines = ["# Backtest report", "", f"Run: `{run_dir.name}`", "",
             "> **Read before interpreting:** fills are BAR-BASED (1-minute trade bars, no bid/ask), IV/Greeks are Black-Scholes "
             "ESTIMATES, open interest and spreads are unavailable (trade-based proxies used). A positive result does not imply profitability.", "",
             "## Portfolio", "", "| Metric | Value |", "|---|---|"]
    for k, v in m.items():
        lines.append(f"| {k} | {v:.4f} |" if isinstance(v, float) else f"| {k} | {v} |")
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return m
