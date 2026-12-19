# Options Trading Signal Bot (Phase 1 backtest + Phase 2 live alerts)

One strategy implementation, two data sources. **Alerts only - the bot never places, modifies or cancels orders.**

| | Phase 1: backtest | Phase 2: live |
|---|---|---|
| Data | offline parquet (1m underlying + 1m option trade bars) | **No offline data.** ThetaData (history, options NBBO/OI/Greeks, calendar, rates, dividends), IBKR (streaming bars, account/positions, earnings), yfinance (cross-check) |
| Shared code | `strategy/`, `indicators/`, `risk/`, `options/contract_selector._rank_and_mark`, `data/synchronization` | same modules |
| Output | CSV logs + performance reports | Telegram alerts + SQLite audit/queue |

## Install
```bash
pip install -r requirements.txt
pytest                      # 141 tests, no credentials/network needed
```

## Phase 1 - backtest
```bash
python -m src.cli inspect-data --data-root "D:/path"        # check bar_label (start vs end) -> config/settings.yaml
python -m src.cli prepare-data --symbols AAPL,SPY,QQQ --data-root "D:/path"
python -m src.cli backtest --symbols AAPL --start 2025-01-01 --end 2025-03-31 --capital 250000 --data-root "D:/path"
python scripts/diagnose_run.py                               # why (no) trades?
python -m src.cli split-test | sensitivity | walk-forward ...
```
SPY and QQQ are required (regime filter). Docs: `docs/strategy_and_methodology.md`, `docs/csv_schemas.md`.

## Phase 2 - live alerts
```bash
cp .env.example .env         # fill TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
python -m src.cli live-check --send-test
python -m src.cli live-warmup                  # builds history from ThetaData/IBKR - no offline data needed
python -m src.cli live-run --no-telegram       # shadow mode first
python -m src.cli live-run                     # alerts to Telegram
python -m src.cli signals | queue | report-position | report-close
```
Full guide, Telegram/ThetaData/IBKR setup, delivery/retry semantics and troubleshooting: `docs/phase2_live_guide.md`.

## Verification status (read this)
* **Tested (offline, mocked):** indicators, rules, regime, selection (backtest and live), risk, fills, Backtrader run, CSVs, no-lookahead
  (prefix invariance), reproducibility, Telegram client/queue/retry/recovery/dedup, SQLite persistence, calendar (holidays/early closes/DST),
  reconciliation, state machine, provider failure handling, signal monitoring, no-order guarantee, secret redaction.
* **NOT verified against real services** (no credentials/data in the build environment): live IBKR and Theta Terminal responses, Telegram
  delivery to your chat, your real parquet files. ThetaData field names come from the v3 documentation; `live-check` prints what your
  terminal actually returns - fix `src/providers/theta_data.py` mappings if any column differs. IBKR bar timestamps use `formatDate=2` (UTC).
* A backtest result is not evidence of profitability. Fills are bar-based approximations; Greeks in the backtest are estimates.

## Known limitations
* No macro/economic calendar exists in ThetaData or IBKR: FOMC/CPI blackouts are manual (`config/events.yaml`). Earnings need an IBKR
  Wall Street Horizon subscription; without it alerts say so (set `require_event_source: true` to refuse signals instead).
* ThetaData calendar/rate/dividend and IBKR WSH response shapes are parsed defensively because their documentation is thin; `live-check`
  shows what your accounts return and the bot falls back (rule calendar, configured rate) when a response cannot be understood.
* SPX has no volume (no VWAP/RVOL) so it yields no signals by default; SPX option root/settlement may need `live.theta.symbol_map`.
* Equity-based lockouts treat deposits/withdrawals as P&L. At-least-once Telegram delivery (rare duplicate after a crash mid-send).
