# Backtrader and options-bot backtesting guide

This guide covers the repository's offline backtesting tools. They do not connect to IBKR, ThetaData, Telegram, or
the live alert pipeline, and they never send broker orders.

## Choose the right runner

There are two different use cases:

1. **Underlying-strategy research:** [`run_backtest`](./backtesting/engine.py) runs a Backtrader strategy on OHLCV bars. It is
   useful for testing technical entry/exit ideas on the underlying, but it does not model option contracts, option
   bid/ask fills, Greeks, or expiry.
2. **Options outcome replay:** [`replay_candidates`](./backtesting/options_replay.py) evaluates candidate decisions against timestamped
   option quotes. It models ask-side entry, bid-side exit, configured costs, tier premium stops, underlying
   invalidation, Target 2, and the 15:45 New York close rule.

Do not treat an underlying-only Backtrader run as an options profitability or WSO v2.7 acceptance study. The
existing Backtrader runner simulates orders from OHLCV bars; it does not fill buys at an option ask or exits at an
option bid. Use the options replay section for contract-level quote paths.

## 1. Run an underlying Backtrader strategy

### Input data

[`run_backtest`](./backtesting/engine.py) requires a pandas `DataFrame` with:

- A timezone-aware `DatetimeIndex`, unique and strictly increasing.
- Completed bars only. The runner cannot detect a still-forming bar.
- `open`, `high`, `low`, `close`, and `volume` columns (column names are case-insensitive).
- Positive OHLC values, non-negative volume, and internally consistent highs/lows.

Use the same bar timeframe, regular-session definition, timezone conversion, and data-cleaning rules throughout a
comparison. Do not feed future bars or indicators calculated with data after the decision time.

### Minimal runnable example

Put a strategy in a Python module, for example `research/ma_cross.py`:

```python
import backtrader as bt

from backtesting import BacktestStrategy


class MovingAverageCross(BacktestStrategy):
    params = (("fast_period", 9), ("slow_period", 21))

    def __init__(self):
        if self.p.fast_period >= self.p.slow_period:
            raise ValueError("fast_period must be less than slow_period")
        fast = bt.indicators.SMA(self.data.close, period=self.p.fast_period)
        slow = bt.indicators.SMA(self.data.close, period=self.p.slow_period)
        self.cross = bt.indicators.CrossOver(fast, slow)

    def next(self):
        if not self.position and self.cross[0] > 0:
            self.buy()
        elif self.position and self.cross[0] < 0:
            self.close()
```

The example's parameters are set by the strategy class. `run_backtest` currently does not accept strategy keyword
arguments, so create a small subclass for each parameter set:

```python
class MovingAverageCross8x34(MovingAverageCross):
    params = (("fast_period", 8), ("slow_period", 34))
```

[`BacktestStrategy`](./backtesting/strategy.py) is only an extension point: it does not automatically load
[`bot.cfg`](./config/bot.cfg) or execute the production signal pipeline. Port the specific rule being tested into
a strategy and keep that implementation aligned with the live rule before comparing its results.

Run it from the repository root:

```python
import pandas as pd

from backtesting import BacktestConfig, run_backtest
from research.ma_cross import MovingAverageCross8x34

raw = pd.read_csv("research/data/AAPL_5m.csv", parse_dates=["timestamp"])
bars = raw.set_index(pd.DatetimeIndex(pd.to_datetime(raw.pop("timestamp"), utc=True)))

result = run_backtest(
    bars,
    MovingAverageCross8x34,
    BacktestConfig(
        initial_cash=25_000,
        commission_rate=0.001,  # Example only; replace with the tested instrument's actual rate.
        contract_multiplier=1.0,
        stake=100,
    ),
    symbol="AAPL",
)

print("Closed trades:", result.closed_trades)
print("Win rate:", result.win_rate_pct)
print("Total return:", result.total_return_pct)
for trade in result.trade_returns:
    print(trade.entry_time, trade.exit_time, trade.return_pct, trade.net_pnl)
```

`commission_rate` is a percentage commission rate applied to premium notional. `stake` is the maximum units per
order; the risk-aware sizer can choose fewer based on stop risk, the account-value allocation cap, and available
cash. `contract_multiplier` scales contract cash cost, market value, commission, and P&L. For underlying stock
tests, a multiplier of `1.0` and a share-sized maximum stake are typical examples. The runner's risk percentages
are configurable assumptions, not portfolio-sizing recommendations.

The runner returns `BacktestResult` with starting/ending value, total return, closed-trade count, win rate, and
per-trade net P&L and return percentage. It does not currently return a Sharpe ratio or run parameter optimization
for you.

## 2. Run an options quote replay

The project options CSV formats are loaded directly from a file or directory:

```python
from datetime import date

from backtesting import load_option_market_data

market_data = load_option_market_data("data")
print(market_data.coverage())
```

Pass a single CSV path instead of `"data"` to load one file. Directory mode detects and combines top-level narrow
and wide-format `*.csv` files and rejects duplicate contract/timestamp observations in the narrow format.

The narrow format requires `ticker`, `expiry`, `timestamp_ny`, `type`, `strike`, `last`, `bid`, `ask`, `volume`,
`open_interest`, `iv`, `spot`, `source`, and `vix`.

The daily OHLCV format in `backtesting_data/AAPL_options_daily_backtest.csv` has separate rows per OCC contract
and trade date, with option and underlying OHLCV plus bid/ask. Run the provided bot-rule daily proxy:

```powershell
uv run python run_backtest.py
```

The runner writes `backtesting_data/AAPL260821C00310000_backtest.png`. The chart has account equity against
starting cash, peak-to-trough drawdown, and the option close with entry/exit markers. The reusable
`backtesting.plotting.save_backtest_plot` function can save the same view to a different path for another run.

`run_backtest.py` uses `DailyUpsideLaunchOptionProxy`, a daily-bar adaptation of the bot's configured filter 06:
the underlying bar must be green, exceed the prior high, have a range at least 1.5 ATR, close in the top 25% of
its range, and have at least 1.5x the prior 50-day average volume. Those thresholds are read from `config/bot.cfg`.
The signal is calculated on the completed underlying daily bar and the fixed call contract is entered at the next
available option bar using a limit no higher than the signal bar's option close. Position size is capped by a
2%-of-equity stop-risk budget, a 10% equity position-value cap, available cash, and the configured maximum units.
The option stop is submitted as a Backtrader stop order using the configured ATM premium-stop percentage. The proxy
places a 2R premium limit target using `[risk] target2_r` (this is a proxy-specific option-premium target, not the
live bot's underlying-price target). It stops new entries after a 3% daily loss or 15% peak-to-trough account
drawdown and closes an open position on the next available bar when one of those limits is detected. Other exits
are the underlying invalidation, the premium stop, the 2R premium target, and the end of available contract history.

These risk limits are **provisional research assumptions**, not client-approved production settings or a guarantee
of profitability. The options contract multiplier is modeled as 100, and the configured commission rate is still an
assumption that should be replaced with verified all-in fees. Daily bars cannot show the sequence of intraday
prices, spreads, or NBBO fills; stop execution, session-loss detection, and account drawdown are therefore only
daily approximations (daily loss is measured from the prior daily equity mark). A stop can fill below its trigger
after a gap, so actual loss can exceed the sizing estimate. The limits control exposure and trading suspension,
but cannot eliminate gaps or guarantee that a losing strategy becomes profitable.

This is deliberately **not the complete live strategy**. It uses only filter 06; it skips the live multi-timeframe
direction gate, other filters and engine consolidation, option-contract selection, Greek/OI/flow gates, scoring,
v2.7 routing, circuit breakers, Target 2, and intraday lifecycle handling. It tests one manually selected fixed
contract, not a rolling portfolio. The file's daily candles also do not provide intraday or verified NBBO fills.
Treat results as an exploratory daily proxy, not a production-strategy replay or acceptance study.

For custom research, `market_data.option_bars(occ_symbol)` returns one contract's daily option OHLCV and
`market_data.underlying_bars(ticker)` returns deduplicated underlying daily OHLCV. `run_backtest` accepts extra
feeds by name via `additional_feeds` and strategy parameters via `strategy_params`. A Backtrader strategy can use
the option feed as `self.data` and retrieve the underlying feed by name with `self.getdatabyname(...)`. If the file
contains zero or invalid option OHLC values, the runner rejects those bars; inspect and explicitly handle no-trade
rows rather than treating zero option prices as executable.

The wide format used by `data/aapl_2021_2023.csv` has bracketed headers such as `[QUOTE_UNIXTIME]` and separate
`C_*`/`P_*` quote and Greek columns for each strike/expiry row. It is detected automatically; the ticker defaults
to the filename prefix (`AAPL` here), or can be specified explicitly with
`load_option_market_data(path, ticker="AAPL")`. The loader normalizes each row into compact numeric columns and
does not expand the entire file into Python call/put objects. `QUOTE_UNIXTIME` is converted from UTC epoch to
America/New_York time and checked against `QUOTE_DATE` and `QUOTE_READTIME`.

Both formats preserve missing/crossed quote values for replay validation rather than filling or correcting them.
The wide source has no open-interest or VIX columns; `C_SIZE`/`P_SIZE` are quote sizes, not open interest, and are
not treated as such. The wide loader's `coverage()["rows"]` counts both call and put observations per source row.
It exposes contract paths through `observations_for_candidate`; its full `.contracts` mapping is deliberately not
materialized to avoid a large memory expansion.

The daily file can also supply bid/ask observations to `replay_candidates_from_option_data`, but it records only
one row per contract per trading date and has no explicit NBBO timestamp. The loader labels each row at 16:00 New
York as a daily observation; it does not set `provider_quote_time` unless the caller explicitly opts in. This
daily data cannot validate intraday quote freshness or intraday stop/fill behavior. Use it for daily-bar strategy
research, not as evidence that the five-second live quote gate passed.

To adapt a selected contract's rows to the replay API:

```python
from datetime import date

quotes = market_data.observations_for_candidate(
    candidate_id="AAPL-20261204-100C",
    ticker="AAPL",
    expiration=date(2026, 12, 4),
    right="CALL",
    strike=100.0,
    timestamp_is_provider_quote_time=False,
)
```

For a complete convenience call, provide `ReplayCandidate` values and a `ReplayConfig`:

```python
from backtesting import replay_candidates_from_option_data

result = replay_candidates_from_option_data(
    candidates,
    market_data,
    config,
    timestamp_is_provider_quote_time=False,
)
```

The adapter matches a standard OCC option symbol to ticker/expiry/right/strike in the CSV and attaches the quote
path to that candidate ID.

The timestamp field is retained as the observation time. By default, the adapter does **not** claim it is the
provider's actual quote timestamp; without that confirmation, the replay correctly rejects observations as
executable. Set `timestamp_is_provider_quote_time=True` only if the dataset producer confirms the timestamp is
the actual NBBO quote time, not the time the chain was downloaded or saved.

The options replay currently expects two JSON Lines (`.jsonl`) files:

- **Candidates:** one row per candidate with the historical baseline and v2.7 eligibility decisions, selected
  contract identity, entry time, expiry, underlying stop, and option Target 2.
- **Quote observations:** timestamped bid/ask and underlying close observations for each candidate contract.

Example candidate row:

```json
{"candidate_id":"AAPL-20261204-100C","timestamp":"2026-12-04T10:00:00-05:00","symbol":"AAPL","engine":"E1","direction":"CALL","bucket":"0DTE","tier":"ATM","contract_symbol":"AAPL261204C00100000","expiration":"2026-12-04","underlying_stop":98.0,"option_target2":4.0,"baseline_eligible":true,"v27_eligible":true}
```

Example quote observations:

```json
{"candidate_id":"AAPL-20261204-100C","timestamp":"2026-12-04T10:00:00-05:00","provider_quote_time":"2026-12-04T10:00:00-05:00","bid":2.00,"ask":2.10,"underlying_close":100.0}
{"candidate_id":"AAPL-20261204-100C","timestamp":"2026-12-04T10:01:00-05:00","provider_quote_time":"2026-12-04T10:01:00-05:00","bid":1.40,"ask":1.50,"underlying_close":100.2}
```

Load, replay, and save the report:

```python
from backtesting import (
    ReplayConfig,
    load_replay_dataset,
    replay_candidates,
    save_replay_report,
)

candidates, quotes = load_replay_dataset(
    "research/data/candidates.jsonl",
    "research/data/option_quotes.jsonl",
)
config = ReplayConfig(
    premium_stop_pct={"ITM": 0.30, "ATM": 0.40, "OTM": 0.50},
    round_trip_commission_per_contract=1.30,  # Provisional example only; replace with verified all-in fees.
    contract_multiplier=100,
)
result = replay_candidates(candidates, quotes, config)
save_replay_report("research/reports/options_replay.json", result)

print("Acceptance passed:", result.acceptance_passed)
for bucket, comparison in result.metrics.items():
    print(bucket, comparison["baseline"], comparison["v27"])
    print("  Tier detail:", comparison["tiers"])
```

[`ReplayConfig`](./backtesting/options_replay.py) also accepts `max_quote_age_seconds` and a spread cap for each expiry bucket. Defaults are a maximum
quote age of 5 seconds, an 8% spread cap for 0DTE, and 15% for the other buckets. An observation without a
timezone-aware provider quote timestamp, with a stale/future timestamp, invalid NBBO, excessive spread, or missing
underlying close is not used. If a valid entry quote or rule-based exit is missing, the trade is reported as
incomplete instead of being assigned a fabricated result.
The multiplier converts per-share option prices to per-contract notional; commissions are subtracted as a
round-trip dollar cost per contract. Verify both with the actual contract and fee schedule.

The supplied [`data/aapl_2021_2023.csv`](./data/aapl_2021_2023.csv) contains 548,163 source rows (1,096,326
call/put observations) across 570 trading dates from 2021-01-04 through 2023-03-31. Its timestamps agree with the
provided date/read-time fields and are daily 16:00 New York snapshots, not intraday quote paths. It can support
daily-close chain lookup/mark research, but cannot verify the live 5-second freshness gate, intraday stops, or
intraday fills. It is AAPL-only and contains neither open interest nor VIX, so it is not sufficient for the full
multi-symbol, per-bucket v2.7 acceptance study.

The smaller [`data/AAPL_2026-12-04_options.csv`](./data/AAPL_2026-12-04_options.csv) has 42 contract rows at one
timestamp. Its `source` is `yfinance`; verify its timestamp semantics before treating it as executable NBBO data.

### What the current options replay does not yet do

- It does **not** regenerate baseline/v2.7 decisions from historical bars. The `baseline_eligible` and
  `v27_eligible` fields must come from a faithful, point-in-time replay of the actual decision rules—not hand-picked
  outcomes or decisions derived from future prices.
- Each candidate has one contract path shared by the baseline and v2.7 comparison. If the two policies would select
  different contracts, this schema is not sufficient for a fair comparison; extend the dataset/model to represent
  both selections before using those results for acceptance.
- It currently exits on the first observed underlying stop, tier premium stop, option Target 2, or applicable EOD
  close. It does not reconstruct every live pipeline feature, including all triggers, Target 1 behavior, contract
  reselection, circuit-breaker state across a portfolio, or strategy-specific timeouts.

The replay reports signals and profitability by expiry bucket and tier. Its overall acceptance flag is true only
when all four expiry buckets have complete outcomes and each bucket improves both signal count and percentage
profitable versus baseline. A passing result is meaningful only if the historical candidate decisions, quote
coverage, execution costs, and contract selection are faithful and independently reviewed.

## 3. Parameters to tune

Tune in this order. First establish reliable data and fills; only then compare strategy settings.

### A. Data and execution assumptions

These can dominate the result, especially for short-dated options:

- Historical window, symbols, session dates, market holidays, and bar interval.
- Completed-bar timestamps and New York session alignment.
- Option quote source, quote timestamp, missing-data policy, and maximum quote age.
- Entry at ask and exit at bid; spread cap by expiry bucket.
- Round-trip commission and other per-contract costs.
- Contract multiplier, stake, and starting cash for the Backtrader runner.

Do not tune a strategy against delayed, stale, mid-only, or incomplete quotes and then treat its result as
executable. The current CSV says `source=yfinance`; verify whether `timestamp_ny` is a provider quote time or only
the local collection time before treating it as executable NBBO.

### B. Signal and indicator parameters

The main existing configuration groups to investigate are in `config/bot.cfg`:

| Group | Parameters to consider |
|---|---|
| `[indicators]` | RSI (14), MACD (12/26/9), ATR (14), Bollinger Band (20, 2.0), ADX (14); volume-average and relative-volume lookbacks |
| `[levels]` | Pivot left/right bars, support/resistance lookbacks, ATR tolerances, minimum touches |
| `[regime]` | Trend EMA/SMA (20/50), ADX range threshold (20), VIX expansion/jump thresholds |
| `[direction]` | Required agreement (3), opposing votes (1), confirmation count (1), relative-volume threshold (1.2) |
| `[trigger]` | Confirmation/trigger timeframe (5m), ATR buffer (0), late-entry threshold/action |
| `[risk]` | Minimum/maximum stop distance (1/3 ATR), Target 1/Target 2 (1R/2R), stop timeframe (15m; 5m for 0DTE), validity and timeouts |
| `[scoring]`, `[grades]` | Score-axis weights, send score (77.5), watch score (75); weights must remain valid and sum to 100 |

Use the exact active values as the baseline. Do not assume changing a threshold always improves results; measure the
effect out of sample and for each expiry bucket.

For example, the current `[risk] time_stop_bars` values are 8 (short momentum), 26 (swing), 78 (position), 4
(0DTE), and 8 (speculative); validity windows are configured separately. Keep the existing values fixed for the
baseline run, then change one engine/expiry-specific setting at a time.

### C. Contract-selection and v2.7 parameters

When researching the v2.7 path, consider these separately from underlying-engine parameters:

| Group | Parameters |
|---|---|
| `[trade_types]` | DTE ranges (0, 1–7, 8–30, 31–90), enabled trade types, preferred order, same-day roots and 14:30 cutoff |
| `[gates]` | Minimum open interest/volume (250/50), quote-age limit (5s), spread caps (8% 0DTE, 15% otherwise), liquidity-volume curve |
| `[v27_contracts]` | Minimum delta and ITM/ATM/OTM boundaries, tier stop percentages, strict-symbol liquidity/spread rules |
| `[v27_routing]` | Neutral-1D score floors (80/85), E3 1-Day minimum (85), E4 additional score floor (90), route timing settings |
| `[v27_circuit_breakers]` | 30-trade window / 35% drawdown, 150% session-loss threshold, OTM stop/resume counts (3/2) |
| CTG settings | Adverse IV shock, commission, dividend yield, reward/risk floor and EMH cap |

Several numerical v2.7 settings are provisional rather than client-approved. The 0.20/0.40/0.60 delta boundaries,
30%/40%/50% premium stops, strict-symbol controls, E4 score floor, and CTG assumptions must be identified as
assumptions in every research report. The supplied 10% capital fraction for drawdown calculations is also an
assumption; changing it changes the drawdown curve.

The v2.7 routing thresholds and client-specified hard gates are not interchangeable with the general `[grades]`
send/watch thresholds. Record both sets in a v2.7 experiment.

Do not switch `[v27_routing] enabled` on because a small backtest looks favorable. It remains off pending a
reproducible, per-bucket acceptance study, review of unresolved client parameters, and the required release
approvals and signal-only verification.

## 4. A disciplined tuning workflow

1. **Freeze a baseline.** Save the source revision, config, data hashes, date range, and execution assumptions.
2. **Split by time.** Use an earlier training window to identify a small number of candidates, a later validation
   window for selection, and a final untouched test window for reporting. Do not randomly shuffle market bars.
3. **Change a small parameter family at a time.** Keep data, contracts, costs, and other settings fixed while
   testing an indicator period or threshold.
4. **Avoid look-ahead.** Calculate indicators only from bars closed by the decision time. Select contracts using
   the chain and quote available then—not today's chain or a future quote.
5. **Compare like with like.** Use the same candidate universe, option contracts where applicable, quote windows,
   fees, and fill assumptions for baseline and v2.7.
6. **Report the distribution, not just the best run.** At minimum include signal count, profitable-trade
   percentage, average percentage return, losses, drawdown, and results by expiry bucket and tier. Include
   incomplete-data counts and a sensitivity check around the selected values.
7. **Keep a final holdout.** After choosing parameters on training/validation data, run them once on the untouched
   test period. Do not keep adjusting them to improve that result.

The repository's existing tests verify the mechanics of the runners; they are not evidence that a trading strategy
is profitable or that the WSO acceptance gate has passed.
