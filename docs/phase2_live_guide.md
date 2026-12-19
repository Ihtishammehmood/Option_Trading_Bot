# Phase 2 - Live alerts-only signal bot

**The bot never places, modifies or cancels orders.** `order_execution_enabled` is hard-locked to false (config validation fails if
you set it true), the IBKR connection is opened `readonly=True`, and a test scans `src/` to prove no order-related call exists.

## Architecture (one strategy, two data sources)
```
IBKR 1m bars -> BarStore -> build_features -> compute_regime -> evaluate_entries   (SAME functions as the backtest)
                                                      |
ThetaData chain (bid/ask/OI/vol/Greeks) -> select_contract_live (spec filters, same ranking as backtest)
                                                      |
reconcile_spot (IBKR vs Theta underlying) -> LiveRisk/PortfolioRisk -> size_position + stops/targets
                                                      |
SQLite: save signal (GENERATED) -> queue Telegram (QUEUED) -> DeliveryWorker (background task) -> DELIVERED / FAILED
```
Telegram delivery runs in its own asyncio task reading a persistent SQLite queue, so a slow/failed Telegram never blocks data or strategy.

## Where every live input comes from (the live bot does NOT use your offline/backtest data)
| Need | Source | Notes |
|---|---|---|
| 1m history for indicator warm-up (default 30 sessions) | **ThetaData** `/v3/stock/history/ohlc` (consolidated `utp_cta`), index via `/v3/index/history/ohlc`; fallback **IBKR** | cached to `data/live/bars`, only missing/incomplete sessions are re-fetched |
| Live underlying bars | **IBKR** keepUpToDate subscription (one request per symbol, then streamed) | no repeated historical requests -> no pacing problem |
| Option chain, bid/ask, Greeks, IV, OI, volume | **ThetaData** snapshots | spec filters applied exactly |
| Market calendar | **ThetaData** `/v3/calendar/year` + `open_today`, merged with built-in NYSE rules (*most restrictive wins*) | catches ad-hoc closures/early closes; falls back to rules if the response can't be parsed |
| Risk-free rate | **ThetaData** `/v3/interest_rate/history/eod` (SOFR) | used for fallback Greeks; config value only if unavailable |
| Dividends / ex-dividend | **ThetaData** `/v3/corporate_action/dividend` | dividend yield for fallback Greeks + "Ex-Dividend Before Expiry" line in the alert |
| Account equity and positions | **IBKR** read-only (`NetLiquidation`, option positions) | equity-based daily/weekly lockouts, real exposure; falls back to configured equity + `report-position` |
| Earnings dates | **IBKR Wall Street Horizon** (needs that IBKR subscription) | blocks the symbol on its earnings day; if unavailable the alert says "no earnings source" |
| Macro events (FOMC/CPI) | *not offered by ThetaData or IBKR* -> `config/events.yaml` | manual blackout windows |
| Previous-day high/low cross-check | **yfinance** daily bars (supplementary) | mismatch > 0.15% blocks that symbol for the day |

### Data-integrity guards added because history now comes from providers
* **Volume-unit calibration** (ThetaData history vs IBKR live): RVOL divides today's volume by history, so mixed units would corrupt it.
  The ratio over overlapping minutes decides: same units -> unchanged; exactly lot-size (x100 / x0.01) -> rescaled and logged; anything
  else -> that symbol is **blocked** (`volume_source_mismatch`). Nothing is guessed.
* **Session completeness**: previous session missing/<90% complete -> symbol blocked for the day (PDH/PDL would be wrong); older incomplete
  sessions are dropped from RVOL history.
* **Venue**: history uses the consolidated venue (`utp_cta`) to match IBKR consolidated TRADES bars; Nasdaq-Basic (`nqb`) is a subset
  and is deliberately not used for history.
* SPX (index) has no volume: VWAP/RVOL are unavailable, so SPX produces no signals unless you relax those rules.

## What differs from the backtest (by necessity, documented)
| Topic | Backtest | Live |
|---|---|---|
| Option data | 1m trade bars only | NBBO quotes, OI, day volume, provider Greeks |
| Spread / OI / quote-age filters | not evaluable (proxies) | applied exactly as specified (10%, 500, 5 s) |
| Greeks | Black-Scholes estimates | provider Greeks; BSM only as labelled fallback |
| Fills | simulated | none - alerts only; stops/targets are *reference levels* |
| Earliest entry | first 5m bar (09:35) | same (`trading_window_start`) |

## Setup
1. `pip install -r requirements.txt`
2. **ThetaData**: run the v3 Theta Terminal (it listens on `http://127.0.0.1:25503`, credentials stay inside the terminal). Needed
   entitlements: option snapshot quotes/greeks, open interest, OHLC. If one is missing the bot reports it and rejects contracts as
   `*_unavailable` - it never invents values. SPX weeklies may use a different root: set `live.theta.symbol_map` (e.g. `{SPX: SPXW}`).
3. **IBKR**: start TWS or IB Gateway, enable API (Edit > Global Config > API > Settings), note the port (TWS paper 7497, live 7496,
   Gateway paper 4002, live 4001), set `live.ibkr.port/client_id`. Subscribe to US equity/ETF (and CBOE index for SPX) real-time data;
   otherwise set `market_data_type: 3` (delayed) - delayed data will be flagged stale and blocks signals by design.
4. **Telegram**: talk to @BotFather -> `/newbot` -> copy the token. Send any message to your bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `chat.id`. Copy `.env.example` to `.env` and fill
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`. (`.env` is git-ignored.)
5. Verify everything: `python -m src.cli live-check --send-test`
6. Build history and check readiness: `python -m src.cli live-warmup` (first run downloads ~30 sessions per symbol from ThetaData; every
   symbol must show `indicators_ready=True` and `blocked=None`). No offline files are needed; `--offline-history DIR` is an optional extra.
7. Shadow run first (no Telegram): `python -m src.cli live-run --no-telegram`; read `outputs/logs/strategy.log`.
8. Production alerts: `python -m src.cli live-run` (Ctrl+C = graceful stop).

## Operating notes
* Cycle: 8 s after every 5-minute bar close, inside market hours (holidays/early closes/DST handled; add ad-hoc closures in config).
* IBKR pacing: one streaming subscription per symbol (limit ~100 market-data lines); steady state makes no historical requests. If you ever see pacing errors (162) reduce `live.symbols` or `warmup_sessions`, or set `history_source: thetadata`.
* Risk uses your real IBKR account (read-only): NetLiquidation for sizing and day/week/peak baselines (first snapshot of each day/week; deposits or
  withdrawals distort these), actual long option positions for exposure. If IBKR account data is unavailable it falls back to `account_equity` +
  positions you report with `report-position` / `report-close`. Active alerts count as *estimated* exposure; each alert states its basis.
* Inspect: `signals`, `queue`; databases/logs: `data/live/state.sqlite`, `outputs/logs/{app,data_quality,strategy,notifications}.log`.

## Safety behaviour
Stale/disconnected/ discrepant data, DEGRADED/HALTED state, missing bars today, lockouts, duplicate/cooldown, expired or invalidated
signals => **no new signal** (reason logged and audited). Stale-data/provider events are aggregated (one alert per kind per
`infra_event_cooldown_minutes`). States: STARTING, CONNECTING, READY, RUNNING, DEGRADED, HALTED, SHUTTING_DOWN, STOPPED.

## Telegram message & delivery
Format = `src/notifications/message_templates.py::DEFAULT_TEMPLATES["signal"]` (override any template via a YAML file referenced by
`live.message_template_path`). Values are HTML-escaped; unavailable fields print `UNAVAILABLE`; messages > 4096 chars are split on line
boundaries. Statuses: GENERATED -> QUEUED -> SENDING -> DELIVERED | FAILED, and INVALIDATED / EXPIRED. A message is DELIVERED only after
Telegram confirms (HTTP 200 + message_id). Retries: exponential backoff (2 s doubling, cap 300 s, 5 attempts), Telegram `retry_after`
honoured, permanent errors (400/401/403) fail immediately and are audited. After a crash, rows left SENDING are re-queued
(at-least-once: a rare duplicate is preferred to a lost signal); alerts older than `telegram_recovery_max_age_minutes`, past their
validity window, or already invalidated are marked EXPIRED/INVALIDATED and never sent late. Observed target/stop levels are
reported as observations ("not an executed trade").

## Troubleshooting
| Symptom | Likely cause / fix |
|---|---|
| `live-check` IBKR FAIL connect | TWS/Gateway not running, API disabled, wrong port, client id in use, "trusted IP" |
| IBKR no bars / code 354 / 10089 | missing real-time subscription (or market closed) |
| Theta `403`/missing OI or volume | subscription lacks that endpoint -> contracts rejected `*_unavailable` |
| Theta connection refused | Theta Terminal v3 not running |
| Constant `stale_quote` rejections | quotes older than 5 s for the chosen strikes (thin contracts) - expected; do not loosen casually |
| Constant `DISCREPANCY` | IBKR delayed data, or wrong `symbol_map`; compare `underlying_price` fields |
| No signals at all | check `strategy.log` + `queue`; run Phase-1 `scripts/diagnose_run.py`; verify `live-warmup` readiness |
| Telegram FAILED 401/403/400 | wrong token/chat id, bot blocked, bot not started by user |
