# Wall Street Options alert bot

Telegram alert bot for US equity and index options (CALL / PUT), built for Mr. Bader. Delivered version: **v1.0**
(milestone 2, 24 October 2026), live on the Hetzner server since 15 October 2026.

The bot **reads market data only**. It never places, modifies or cancels orders:
- the IBKR connection is opened with `readonly=True` and market data type 1 (live, no delayed data);
- every IBKR call goes through the wrapper in `core/ib_data.py`, which blocks all order methods and logs at
  startup that the block is active;
- no IBKR snapshot requests (`snapshot=False`, they are billed).

## What it does

Every minute of the regular US session (about 8 s after each 1-minute bar closes), the bot builds technical
candidates, evaluates an option chain, records candidate decisions, and manages existing signal lifecycles.
Current v2.7 work uses the configured 15 equities, SPX/SPY/QQQ, and VIX as volatility context. Six closed-bar
timeframe biases and four independent expiry-bucket route decisions are calculated and attached to option-stage
candidate records. Legacy 4H and VWAP inputs have been removed from the live direction, score, and signal-trigger
paths.

The v2.7 routing enforcement switch is currently **off** (`[v27_routing] enabled = false`). The existing alert path
therefore remains in effect; do not treat the recorded route snapshot as an alert eligibility decision.

Entries, exits and how results are counted: `docs/entries_and_exits.md` (with real examples).
The filter rules: `docs/Filter_Definition_Sheet.docx`.

## Layout

```
bot/
  run_bot.py            entry point (main loop, health, kill switch)
  settings.py           BASE_PATH, config loader, logging (New York time in every line)
  config/bot.cfg        every threshold, weight, gate, trade type, watchlist, channel and time (one file)
  config/templates/     alert and follow-up texts (English + Arabic), labels.json
  config/events.csv     earnings / CPI / FOMC (refreshed automatically every day)
  assets/               logo and fonts for the image card
  core/                 IBKR data (ib_async), ThetaData client and Terminal, bars, calendar, events, SQLite store
  analysis/             indicators, patterns, filters, engines, regime, direction gate
  options/              chain, gates, selection, IV Rank, flow (E5)
  signals/              pipeline (one cycle), scoring, risk (levels and prices), state machine, recorder (reports)
  alerts/               formatter, image card, Telegram output
  ops/health.py         freshness, provider status, kill switch, resource usage
  tools/                update_events.py (earnings and macro dates), filter_sheet.py
backtesting/            isolated Backtrader runner and strategy extension point
docs/                   documentation
```

Created at runtime and not in the repository: `bot/.env`, `bot/data/` (SQLite `bot.db`), `bot/logs/` (one
timestamped log file per run), `bot/outbox/` (messages written instead of sent when a channel has no chat id or in
dry run), `bot/reports/`.

## Requirements

- Python 3.11 (server: 3.11.8 in `/home/botops58/Desktop/code/.venv`), packages pinned in `bot/requirements.txt`.
- IBKR TWS or IB Gateway logged in to an account with live US stock and index market data, API on port 7496
  (`[ibkr]` in `bot.cfg`).
- ThetaData Terminal v3 (Options Standard), port 25503 (`[theta]`); the bot starts it when it is not running
  (`terminal_dir`).
- `bot/.env` (see `bot/.env.example`): `THETADATA_API_KEY`, `TELEGRAM_BOT_TOKEN`. Never commit it.

## Run

```
cd bot
python run_bot.py              # runs until stopped (Ctrl+C, clean shutdown)
python run_bot.py --minutes 30 # stops after 30 minutes
```

`[general] run_mode`: `live_send` posts to Telegram; `dry_run` writes every message to `bot/outbox/` instead.
Every config getter raises `ConfigError` on a missing or invalid key, so a bad `bot.cfg` stops the bot at startup
with a clear message.

## Offline backtesting

The `backtesting` package provides a standalone Backtrader runner for strategy research. Pass a pandas OHLCV
DataFrame with timezone-aware, unique, increasing timestamps and completed bars to `run_backtest`, and implement
each strategy as a `BacktestStrategy` subclass. Cash, commission rate, contract multiplier, and stake must be
provided explicitly. Results include total return, win rate, and each closed trade's net return against its entry
notional.

Usage instructions, examples, tunable settings, and options-replay limitations are in
[backtrader_engine.md](./backtrader_engine.md).

This package is not imported by `run_bot.py` and does not provide production strategies or the required WSO v2.7
historical acceptance study. The v2.7 enforcement switch must remain off until a reproducible bucket-by-bucket
acceptance study passes. The runner cannot verify that input bars are closed, so that must be guaranteed by the
data preparation step.

### Options quote collection and historical replay

`backtesting.load_option_market_data("data")` loads and combines narrow option-chain CSV files and the bracketed
wide format in `data/aapl_2021_2023.csv`. It also supports the daily per-contract OHLCV file in
`backtesting_data/AAPL_options_daily_backtest.csv`. Use `OptionMarketData.option_bars(occ_symbol)` to get a
specific contract's daily option OHLCV bars for `run_backtest`. `run_backtest.py` demonstrates a daily-only proxy
for the bot's configured daily upside-launch filter; it is not the full live strategy. The narrow format includes
ticker, expiry, timestamp, right, strike, quotes, volume, open interest, IV, spot, source, and VIX. The wide format
has separate call/put quote and Greek columns and is stored compactly. Missing/invalid values are not repaired.
Historical daily timestamps are observations, not automatically verified provider quote times.

`backtesting.replay_candidates` replays precomputed baseline/v2.7 candidate decisions against timestamped option
quote observations. Use `backtesting.replay_candidates_from_option_data` to match candidate contract symbols
against the loaded CSV rows; set `timestamp_is_provider_quote_time=True` only if the data provider confirms that
`timestamp_ny` is the actual quote timestamp rather than a capture time. The replay uses ask-side entries, bid-side exits, spread and quote-age gates,
tier premium stops,
underlying invalidation, option Target 2, and the 15:45 New York close rule. It reports results per expiry bucket
and tier and fails the acceptance gate if any bucket is incomplete or does not improve both signal count and
profitability. Candidate decisions must come from a faithful historical replay of the actual decision logic;
this function does not infer them from future prices.

Replay inputs are JSONL files loaded with `backtesting.load_replay_dataset`. Candidate records contain
`candidate_id`, timezone-aware `timestamp`, `symbol`, `engine`, `direction`, `bucket`, `tier`, `contract_symbol`,
`expiration`, `underlying_stop`, `option_target2`, `baseline_eligible`, and `v27_eligible`. Quote records contain
`candidate_id`, timezone-aware `timestamp` and `provider_quote_time`, `bid`, `ask`, and `underlying_close`. A row
without a provider quote time is not considered executable. Call `backtesting.save_replay_report` to persist the
bucket/tier report.

The wide AAPL dataset contains daily 16:00 New York chain snapshots across 570 trading dates (2021-01-04 through
2023-03-31), not intraday quote paths. It can support daily-close chain lookup/mark research, but cannot verify
5-second quote freshness, intraday stops, or intraday fills. It also lacks open interest and VIX and covers only
AAPL. The newer daily OHLCV file contains 252 trading dates and 15,204 OCC contracts from 2025-12-04 through
2026-12-04. It enables single-contract daily-bar Backtrader experiments, but does not dynamically roll contracts
or generate historical bot decisions. The smaller sample file has one timestamp only. Historical acceptance still
requires quote data appropriate to the tested cadence, validated timestamp semantics, and faithfully replayed
candidate decisions. The `wallstreet` dependency has been removed from the backtesting path.

## WSO v2.7 rollout status

The implementation now includes six-timeframe closed-bar bias snapshots, independent expiry-bucket routing, the
E3 1-Day override, configurable tier selection and premium stops, CTG/G09, strict-symbol contract checks,
drawdown/session-loss/OTM circuit breakers, lifecycle telemetry, and the 15:45 New York EOD close. These controls
are enforced only when `[v27_routing] enabled = true`; the setting remains **false**.

Several numerical values are engineering defaults because the client specification does not define them. They are
configurable and marked provisional in `config/bot.cfg`; they are not represented as client-approved values. In
particular, review the delta boundaries and special-symbol limits, E4 score floor, CTG pricing assumptions, and
per-trade capital fraction before any enablement.

**Release gates still outstanding:** no reproducible WSO historical replay has been run to compare baseline and
v2.7 by each expiry bucket and tier, so the binding acceptance criterion has not been demonstrated. The generic
Backtrader runner is not that options-contract replay. Relay-side order blocking has not been independently
verified from this checkout, and the required 7-calendar-day / 5-session signals-only production verification has
not been performed. Keep the routing switch off and do not deploy as a production v2.7 release until those gates
are completed and approved.

## Server (Hetzner, Ubuntu 24.04)

| Service | What |
|---|---|
| `alert-bot.service` | the bot (`/home/botops58/Desktop/code/bot`, user `botops58`); waits for the IB API port, restarts always, clean stop on SIGINT |
| `theta-terminal.service` | ThetaData Terminal (API key from `bot/.env`) |
| `trading-monitor.timer` | every minute: IBKR API watchdog + bot / Terminal / disk liveness, alerts to the private server channel |

TWS runs in the RDP desktop session under IBC (automatic login, daily restart 05:00 UTC, weekly IBKR Mobile
approval). After a server reboot, one RDP login starts the desktop session and TWS.

Open signals are kept in SQLite, so tracking resumes after every restart.

## Deployment: push to main

The server deploys `main` by itself. Every 2 minutes it reads the repository (read-only key) and:

1. posts every push, on any branch, to the private Server channel (who pushed, commits);
2. when `main` has a new commit that changes `bot/`, checks it, copies `bot/` onto the server, restarts the bot and
   verifies that it stays up for 90 seconds; if it does not, the previous version is restored automatically;
3. posts the result (deployed, refused with the reason, rolled back) and every bot start and stop.

`bot/.env`, `bot/data/`, `bot/logs/`, `bot/outbox/`, `bot/reports/` and `bot/config/events.csv` on the server are
never overwritten. A changed `bot/requirements.txt` is installed into the bot's venv before the deploy.

A commit is refused (the bot keeps running the previous version) when:
- a `.py` file does not compile, or the new requirements cannot be installed;
- it contains an order call (`placeOrder`, `cancelOrder`, `MarketOrder`, `LimitOrder`, `bracketOrder`, ...) or
  changes the order block, the read-only connection or market data type 1 in `core/ib_data.py`;
- it asks for snapshot or delayed market data, uses `ib_async` outside `core/ib_data.py`, or refers to the TWS, IBC,
  firewall or deployment files of the server;
- `bot.cfg [ibkr] port` is not 7499.

The bot reaches TWS only through an order-filter relay (port 7499), which drops place/cancel/exercise messages, and
the firewall blocks the TWS ports for the bot's user. The bot reads market data only and never trades.

## Code conventions

- `.py` files are ASCII only; Arabic text and emoji live in the UTF-8 templates and `labels.json`.
- `logging` only (no `print`); paths from the frozen absolute `BASE_PATH` in `settings.py`.
- Levels and decisions use completed bars only; a level crossed by a forming bar is provisional.
- Thresholds belong in `bot.cfg`, not in the code.
