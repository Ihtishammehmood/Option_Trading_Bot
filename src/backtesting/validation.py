"""Out-of-sample, walk-forward and parameter-sensitivity runners (fixed rules; tuning only on in-sample windows)."""
from __future__ import annotations
import itertools
from pathlib import Path
import pandas as pd
from src.backtesting.cerebro import apply_overrides, run_backtest
from src.core.config import AppConfig


def _summary(run_dir: Path) -> dict:
    s = pd.read_csv(Path(run_dir) / "performance_summary.csv")
    return dict(zip(s["metric"], s["value"]))


def split_test(cfg: AppConfig, symbols, is_start, is_end, oos_start, oos_end, data_root=None, out="outputs/reports") -> pd.DataFrame:
    """Run IS and OOS with IDENTICAL parameters. Keep the OOS window untouched by any tuning."""
    rows = []
    for name, a, b in (("in_sample", is_start, is_end), ("out_of_sample", oos_start, oos_end)):
        d = run_backtest(cfg, symbols, a, b, data_root, tag=f"_{name}")
        rows.append({"segment": name, "start": a, "end": b, "run": d.name, **_summary(d)})
    df = pd.DataFrame(rows); Path(out).mkdir(parents=True, exist_ok=True)
    df.to_csv(Path(out) / "is_oos_comparison.csv", index=False)
    return df


def sensitivity(cfg: AppConfig, symbols, start, end, grid: dict[str, list], data_root=None, out="outputs/reports") -> pd.DataFrame:
    """One-at-a-time sweep around the baseline: each parameter varied alone."""
    rows = []
    base = run_backtest(cfg, symbols, start, end, data_root, tag="_sens_base")
    rows.append({"param": "BASELINE", "value": "", "run": base.name, **_summary(base)})
    for k, vals in grid.items():
        for v in vals:
            d = run_backtest(apply_overrides(cfg, {k: v}), symbols, start, end, data_root, tag=f"_sens")
            rows.append({"param": k, "value": v, "run": d.name, **_summary(d)})
    df = pd.DataFrame(rows); Path(out).mkdir(parents=True, exist_ok=True)
    df.to_csv(Path(out) / "parameter_sensitivity.csv", index=False)
    return df


def walk_forward(cfg: AppConfig, symbols, start, end, train_months: int, test_months: int, grid: dict[str, list],
                 data_root=None, out="outputs/reports", min_trades: int = 20, objective: str = "expectancy") -> pd.DataFrame:
    """Rolling windows: choose best grid point on TRAIN (objective, min trades), evaluate once on the following TEST window."""
    keys = list(grid)
    combos = [dict(zip(keys, c)) for c in itertools.product(*grid.values())] or [{}]
    t0, tend = pd.Timestamp(start), pd.Timestamp(end)
    rows = []
    while True:
        tr_end = t0 + pd.DateOffset(months=train_months) - pd.Timedelta(days=1)
        te_start, te_end = tr_end + pd.Timedelta(days=1), tr_end + pd.DateOffset(months=test_months)
        if te_end > tend:
            break
        best, best_score = None, -float("inf")
        for c in combos:
            d = run_backtest(apply_overrides(cfg, c), symbols, str(t0.date()), str(tr_end.date()), data_root, tag="_wf_train")
            m = _summary(d)
            score = float(m.get(objective, float("nan")))
            if float(m.get("trades", 0)) >= min_trades and score == score and score > best_score:
                best, best_score = c, score
        if best is None:
            rows.append({"train_start": t0.date(), "train_end": tr_end.date(), "test_start": te_start.date(), "test_end": te_end.date(),
                         "chosen": "NONE(min_trades not met)"})
        else:
            d = run_backtest(apply_overrides(cfg, best), symbols, str(te_start.date()), str(te_end.date()), data_root, tag="_wf_test")
            rows.append({"train_start": t0.date(), "train_end": tr_end.date(), "test_start": te_start.date(), "test_end": te_end.date(),
                         "chosen": str(best), f"train_{objective}": best_score, "run": d.name, **_summary(d)})
        t0 = t0 + pd.DateOffset(months=test_months)
    df = pd.DataFrame(rows); Path(out).mkdir(parents=True, exist_ok=True)
    df.to_csv(Path(out) / "walk_forward.csv", index=False)
    return df
