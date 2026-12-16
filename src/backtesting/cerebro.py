"""Assemble data, Cerebro and run one backtest."""
from __future__ import annotations
import hashlib, json, platform
from pathlib import Path
import backtrader as bt
import pandas as pd
from src.backtesting.csv_logger import RunLogger
from src.backtesting.engine import Context, OptionsStrategy
from src.backtesting.feeds import make_clock, make_feed, to_feed_frame
from src.core.config import AppConfig
from src.data.data_quality import validate_underlying
from src.data.normalization import dataset_paths, load_underlying_1m
from src.options.chain import OptionStore
from src.strategy.entry_rules import evaluate_entries
from src.strategy.equity_analysis import build_features
from src.strategy.market_regime import attach_regime, compute_regime

WARMUP_DAYS = 120


def apply_overrides(cfg: AppConfig, overrides: dict | None) -> AppConfig:
    """overrides like {'strategy.entry.minimum_adx': 25} -> new validated AppConfig."""
    if not overrides:
        return cfg
    d = cfg.model_dump()
    for k, v in overrides.items():
        cur = d
        parts = k.split(".")
        for q in parts[:-1]:
            cur = cur[q]
        cur[parts[-1]] = v
    return AppConfig.model_validate(d)


def _instrument_types(cfg: AppConfig) -> dict[str, str]:
    m = {"equities": "EQUITY", "etfs": "ETF", "indices": "INDEX"}
    return {s: m.get(g, g.upper()) for g, syms in cfg.instruments.items() for s in syms}


def run_backtest(cfg: AppConfig, symbols: list[str] | None = None, start: str | None = None, end: str | None = None,
                 data_root: str | None = None, out_parent: str | None = None, tag: str = "", report: bool = True) -> Path:
    symbols = symbols or cfg.symbols
    start, end = start or cfg.backtest.start, end or cfg.backtest.end
    if start:
        pd.Timestamp(start)
    if end:
        pd.Timestamp(end)
    refs = [s for s in cfg.regime_references] if cfg.strategy.entry.regime_filter_enabled else []
    load_from = (pd.Timestamp(start) - pd.Timedelta(days=WARMUP_DAYS)) if start else None
    logger = RunLogger(out_parent or cfg.backtest.output_dir, tag)
    quality: list[dict] = []
    feats, und_close, bars1m = {}, {}, {}
    need = list(dict.fromkeys(symbols + refs))
    for s in need:
        try:
            b = load_underlying_1m(cfg, s, data_root, start=load_from, end=end)
        except Exception as e:                                     # missing symbol: report, never silently skip
            quality.append({"timestamp": "", "symbol": s, "issue": f"underlying_unavailable:{type(e).__name__}:{e}", "count": 1})
            continue
        bars1m[s] = b
        und_close[s] = b.set_index("bar_end")["close"]
        feats[s] = build_features(b, cfg)
    missing_refs = [r for r in refs if r not in feats]
    if missing_refs:
        for r in missing_refs:
            quality.append({"timestamp": "", "symbol": r, "issue": "regime_reference_missing_all_signals_neutral", "count": 1})
    regime = compute_regime(feats[refs[0]], feats[refs[1]]) if (len(refs) == 2 and not missing_refs) else pd.Series(dtype=object)
    traded = [s for s in symbols if s in feats]
    events, feeds = {}, {}
    for s in traded:
        f = attach_regime(feats[s], regime) if len(regime) else feats[s].assign(regime="NEUTRAL")
        f["symbol"] = s
        if start:
            f = f[f["bar_end"] > pd.Timestamp(start)]
        ev = evaluate_entries(f, cfg)
        events[s] = {t: g.to_dict("records") for t, g in ev.groupby("bar_end")} if len(ev) else {}
        feeds[s] = to_feed_frame(f)
        iss = validate_underlying(pd.read_parquet(dataset_paths(cfg, s, data_root)["underlying"], columns=["ts_et", "open", "high", "low", "close", "volume"]))
        for k, c in (iss["issue"].value_counts().items() if len(iss) else []):
            quality.append({"timestamp": "", "symbol": s, "issue": f"underlying:{k}", "count": int(c)})
    if not traded:
        for q in quality:
            logger.write("data_quality", q)
        logger.close()
        raise RuntimeError(f"No tradable symbols had data. See {logger.dir / 'data_quality.csv'}")
    stores = {s: OptionStore(cfg, s, data_root) for s in traded}
    ctx = Context(cfg, logger, traded, stores, und_close, events, _instrument_types(cfg))

    cerebro = bt.Cerebro(stdstats=False)
    idx = sorted(set().union(*[set(feeds[s].index) for s in traded]))
    cerebro.adddata(make_clock(pd.DatetimeIndex(idx)))
    for s in traded:
        cerebro.adddata(make_feed(feeds[s], s), name=s)
    cerebro.broker.setcash(cfg.backtest.initial_capital)
    cerebro.addstrategy(OptionsStrategy, ctx=ctx)
    cerebro.run(runonce=False, preload=True)

    for s in traded:
        quality.extend(stores[s].quality)
    for q in quality:
        logger.write("data_quality", q)
    cfg_json = json.dumps(cfg.model_dump(), sort_keys=True, default=str)
    meta = dict(strategy_version=cfg.strategy.version, symbols=traded, start=start, end=end,
                config_sha256=hashlib.sha256(cfg_json.encode()).hexdigest(), config=json.loads(cfg_json),
                python=platform.python_version(), backtrader=bt.__version__, pandas=pd.__version__,
                data_files={s: {k: [v.stat().st_size, v.stat().st_mtime] if v.exists() else None
                                for k, v in dataset_paths(cfg, s, data_root).items()} for s in traded},
                summary=ctx.summary, fill_model="bar-based (trade bars, no quotes) - not quote replay",
                greeks="Black-Scholes estimates, not exchange Greeks")
    logger.metadata(meta)
    logger.close()
    if report:
        from src.backtesting.reports import generate_report
        generate_report(logger.dir, cfg)
    return logger.dir
