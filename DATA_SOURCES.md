# Wall Street Options alert bot: data sources

Version in this package: GitHub `main`, commit `75be20c` (10 November 2026). The server deploys `main` automatically,
so this is the code and the `bot/config/bot.cfg` the server runs (the deploy copies `bot/`; only `.env`, runtime data
and `events.csv` stay as they are on the server).

The bot sends alerts only. It never places, changes or cancels orders.

## 1. Interactive Brokers (stocks, ETFs and indices, live data only)

Code: `bot/core/ib_data.py` (library `ib_async`).

What the bot reads:
- Streaming quotes (`reqMktData`, market data type 1 = live, no snapshots, no delayed data) for every symbol.
- Historical TRADES bars at startup: daily (2 years), 30-minute (6 months, built into 1H and 4H bars anchored at
  09:30), 5-minute (4 weeks, for the time-of-day volume profile).
- Today's 1-minute bars with `keepUpToDate` (the live 1-minute feed the minute cycle runs on).
- No option data is taken from IBKR. All option data comes from ThetaData (section 2).

Symbols (`bot.cfg [watchlist]`):
- 15 companies: NVDA, AAPL, MSFT, GOOGL, AMD, AVGO, MU, CRM, CRWD, META, MSTR, PLTR, AMZN, INTC, TSLA
- ETFs: SPY, QQQ. Index: SPX (options under the SPXW root).
- Context only, no alerts: VIX (market regime) and NDX (on probation, see below).
- SPX and VIX have no volume; their volume and VWAP inputs come from SPY (`volume_proxy`).

IBKR market data subscriptions (non-professional, from the account's subscription list of September 2026; confirm
the current list in IBKR Client Portal):

| Subscription | Monthly cost | Used for |
|---|---|---|
| CBOE Streaming Market Indexes | USD 3.50 | SPX, VIX |
| NASDAQ (Network C/UTP) L1 | USD 1.50 | Nasdaq-listed stocks, QQQ |
| NYSE (Network A/CTA) L1 | USD 1.50 | NYSE-listed stocks |
| NYSE American, BATS, ARCA, IEX, Regional (Network B) L1 | USD 1.50 | SPY and other Network B symbols |
| OPRA (US options) L1 | USD 1.50, waived with USD 20 monthly commissions | not used by the bot |

- NDX is not covered by these subscriptions: IBKR answers error 354 (not subscribed) since 7 November, so NDX has no
  data. It needs an IBKR Nasdaq index subscription before it can be moved from `context` to `indexes`.
- IBKR gives live API data only to a funded account.

Connection on the server: TWS (live account) runs on the server. The bot connects to `127.0.0.1:7499`, an
order-filter relay in front of TWS that drops every order message (`bot.cfg [ibkr]`, client id 71). On another
machine, `[ibkr] port` must point to that machine's TWS or IB Gateway.

## 2. ThetaData (all option data)

Plan: ThetaData Options Standard, monthly (subscribed 13 September 2026; USD 80 per month at that time), personal use.

Access: the Theta Terminal v3 (`ThetaTerminalv3.jar` with Java 21) runs on the server as `theta-terminal.service`
and answers on `127.0.0.1:25503` (`bot.cfg [theta]`). The API key is `THETADATA_API_KEY` in `bot/.env` (not in this
package). One Terminal per account can run at a time. The Terminal itself is not in the repository (`[theta]
terminal_dir`). Client code: `bot/core/theta_client.py`, `bot/core/theta_terminal.py`.

Endpoints the bot calls:

| Endpoint | Code | Used for |
|---|---|---|
| `/option/snapshot/greeks/first_order` | `options/chain.py` | chain: bid, ask, delta, theta, IV, underlying price |
| `/option/snapshot/ohlc` | `options/chain.py` | today's option volume |
| `/option/snapshot/open_interest` | `options/chain.py` | open interest (the previous day's value) |
| `/option/history/trade_quote` | `options/flow.py` | option trades with the quote at trade time (flow: ask or bid side, sweeps) |
| `/option/history/eod` | `options/flow.py` | daily option volume (5-day average) |
| `/option/history/greeks/eod` | `options/iv_rank.py` | daily IV history for IV Rank (measured and shown; it no longer gates or scores) |

## 3. Event calendar (free sources)

Code: `bot/tools/update_events.py`, writes `bot/config/events.csv` (runs at startup and daily before the open).
- CPI: the BLS release calendar (iCalendar, `bot.cfg [events] bls_ics_url`), read with `curl_cffi`.
- FOMC: decision dates listed in `bot.cfg [events] fomc_dates`.
- Earnings: `yfinance` for the next date of each company, confirmed with the Nasdaq earnings calendar (before open
  or after close).
- Rows added by hand in `events.csv` always win.

## 4. Other

- Market calendar (holidays, half days): the `pandas_market_calendars` library, no external data.
- Telegram Bot API: output only (alerts, follow-ups, server notices). The token is `TELEGRAM_BOT_TOKEN` in
  `bot/.env`; channel ids are in `bot.cfg [telegram]`.

## 5. Local research options data

Backtesting reads CSV files from `data/` through `backtesting/options_data.py`. It supports:

- The narrow format with `ticker, expiry, timestamp_ny, type, strike, last, bid, ask, volume, open_interest, iv,
  spot, source, vix`. Rows are grouped by ticker, expiry, option right, and strike.
- The wide historical chain format in `data/aapl_2021_2023.csv`, with bracketed headers such as
  `[QUOTE_UNIXTIME]`, `[EXPIRE_DATE]`, `[C_BID]`, `[P_ASK]`, and `[STRIKE]`. Each row is converted lazily into the
  relevant call/put quote path without expanding the full file into Python objects. Its ticker is inferred from
  the filename (`AAPL`) unless provided explicitly.

Missing/non-finite values remain missing; invalid NBBO rows are not silently repaired. The wide file has no open
interest or VIX columns. `C_SIZE` and `P_SIZE` are quote sizes, not open interest.

The wide file contains 548,163 source rows, representing 1,096,326 call/put observations across 570 trading dates
from 2021-01-04 to 2023-03-31. The Unix timestamp agrees with `QUOTE_DATE` and `QUOTE_READTIME`; observations are
daily 16:00 New York snapshots, not intraday paths. This supports daily-close chain lookup/mark research but
cannot validate the live 5-second freshness gate, intraday stops, or intraday fills. It is AAPL-only and cannot
alone establish the full per-bucket v2.7 acceptance result.

The smaller `data/AAPL_2026-12-04_options.csv` has 42 AAPL call/put rows at one timestamp
(`2026-12-04 11:19:25` New York time), with `source=yfinance`. Both loaders preserve the timestamp as observation
time, but the replay adapter only treats it as verified provider quote time when explicitly requested. Confirm
timestamp semantics with the data producer before using observations as executable NBBO.

Live option data continues to come from ThetaData as described above.

### Daily option OHLCV bars

`backtesting_data/AAPL_options_daily_backtest.csv` is a daily historical file with one row per trade date and OCC
contract. It contains option OHLCV, bid/ask and sizes, open interest, underlying OHLCV, and a `last_trade` field.
The loader supports it directly; `OptionMarketData.option_bars(occ_symbol)` returns OHLCV bars for one contract,
ready for `backtesting.run_backtest`. The file covers 252 trading dates from 2025-12-04 through 2026-12-04 and
15,204 OCC contracts. In the loaded rows, 211,026 have positive uncrossed bid/ask; this is a computed NBBO
validity count, independent of the file's `quote_valid` flag.

The file has daily granularity and no explicit timestamp for the bid/ask quote. Its `last_trade` field is not
assumed to timestamp the quote. The loader labels bars/observations at 16:00 New York on `trade_date`. The
`run_backtest.py` example applies only the bot's daily filter 06 as a proxy to one fixed contract; it omits the
live direction gate, multi-timeframe filters, scoring, contract selection, flow, and lifecycle logic. A Backtrader
run uses daily option OHLC candles and simulated bar fills; it does not reproduce NBBO execution, intraday stops,
or the live five-second freshness check. Individual contracts have limited lifetimes and are not dynamically
selected or rolled. Zero-priced/no-trade option bars are retained and rejected by the Backtrader runner rather
than interpreted as executable prices.

## 6. Not in this package

- `bot/.env` (ThetaData key, Telegram token). Template: `bot/.env.example`.
- Runtime data: `bot/data/` (SQLite database), `bot/logs/`, `bot/outbox/`, `bot/reports/`.
- The server's own files outside the repository (deploy pipeline, order-filter relay, firewall, TWS and IBC).
