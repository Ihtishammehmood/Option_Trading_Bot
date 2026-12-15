# Options Trading Signal Bot

**Status:** Phase 1 (historical backtesting engine) implemented and tested on synthetic data in your schema. Phase 2 (live bot,
Telegram, SQLite) is NOT started - per the spec it begins only after Phase 1 is verified on your real data. No code places orders.

## Phase 1 execution guide
```bash
pip install -r requirements.txt
# 1. data: data/offline/<SYM>_Compiled/<SYM>_{contracts,option_volume_1m,underlying_1m}.parquet  (or pass --data-root)
python -m src.cli inspect-data --data-root "D:/path"              # check bar_label (start vs end) -> config/settings.yaml
python -m src.cli validate-data AAPL --data-root "D:/path"
python -m src.cli prepare-data --symbols AAPL,SPY,QQQ --data-root "D:/path"   # one-off partitioning of option files (much faster)
python -m src.cli backtest --symbols AAPL --start 2024-01-01 --end 2025-12-31 --data-root "D:/path" --capital 250000
python -m src.cli report --run-id run_2026_12_15_001
python -m src.cli split-test 2024-01-01 2024-12-31 2025-01-01 2025-12-31 --symbols AAPL
python -m src.cli sensitivity 2024-01-01 2025-12-31 --symbols AAPL
python -m src.cli walk-forward 2024-01-01 2025-12-31 --train-months 6 --test-months 2 --symbols AAPL
pytest
```
SPY and QQQ must be present (regime filter); otherwise every signal is NEUTRAL and the gap is written to data_quality.csv.
Edit assumptions in `config/` (multiplier, risk-free rate, dividend yields, slippage, risk limits). Override ad hoc: `--set key=value`.
Docs: `docs/strategy_and_methodology.md`, `docs/csv_schemas.md`, `docs/phase1_data_assessment.md`.
