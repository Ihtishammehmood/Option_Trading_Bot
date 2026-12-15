# Phase 1 – Dataset assessment (from the schema supplied; NOT yet verified on real files)

## What the compiled files contain (per symbol)
| File | Content |
|---|---|
| `<SYM>_underlying_1m.parquet` | 1-minute OHLCV, `ts_et` (naive ET) + `ts_utc` |
| `<SYM>_option_volume_1m.parquet` | 1-minute option **trade** bars per contract: open/high/low/close/vwap/volume/count |
| `<SYM>_contracts.parquet` | contract_id, expiration, strike, right |

## Gaps versus the strategy spec
| Spec need | Status | Consequence |
|---|---|---|
| bid / ask | **Missing** | No quote-level fills; max-spread (10%) and quote-age filters cannot be evaluated |
| open interest | **Missing** | Min-OI 500 filter cannot be evaluated |
| IV, Delta/Gamma/Theta/Vega | **Missing** | Only estimable (Black-Scholes on last-trade price) – must be labelled estimates, not exchange Greeks |
| contract multiplier | **Missing** | Must be supplied; not assumed to be 100 |
| option volume | Provided (per minute) | Cumulative-to-timestamp computed causally |
| underlying price at option bar | Derivable | Join on bar timestamp |
| SPY, QQQ underlying | Needed for regime | Only AAPL schema seen; SPY/QQQ files must exist |
| SPX options | Unknown | Index options have different settlement/multiplier |

## Decisions required before the options/fill layer (Step 5-6)
1. **Fill model**: trade-bar based. Proposal: entry at next bar's `high`-biased price (or vwap + slippage), exit at next bar's `low`-biased price, plus configurable slippage; labelled "bar-based, not quote replay". Zero-trade minutes => no fill.
2. **Filters without data**: OI filter and spread filter are replaced by *traded-volume/trade-count* liquidity filters (configurable, clearly logged as substitutes).
3. **Delta**: Black-Scholes estimate using last trade price, rate/dividend assumptions in config.
4. **Bar label** (`start` vs `end`): confirm via `inspect-data` (`underlying_checks.csv`) and set `data.bar_label`.

## Honest scope note
A 5-minute strategy on 1-minute trade bars is testable, but results are a bar-based approximation and must not be described as quote-accurate.

## Update: IV and Greeks (decision: derive via Black-Scholes)
Implemented in `src/options/greeks.py` and `src/options/implied_volatility.py`.
- Model: Black-Scholes-Merton (European, continuous dividend yield `q`), IV by vectorised bisection on the option price.
- Input price: last trade in the 1m bar (`close`, configurable to `vwap`), joined to the underlying at the same timestamp.
- Unsolvable cases return NaN with a status (`NO_PRICE`, `NO_TIME`, `BELOW_INTRINSIC`, `ABOVE_MAX`, `BAD_INPUT`); nothing is invented.
- Every row carries audit columns: `greeks_method`, `greeks_r`, `greeks_q`, `greeks_price_col`, `greeks_is_estimate`.
- Units: theta per calendar day; vega per 1 vol point.
Known limitations (documented, not hidden):
1. American-style equity options: early-exercise premium ignored (matters for deep ITM puts and high-dividend names).
2. Last-trade price in an illiquid minute can be stale/off-market, giving noisy IV and delta; rows with zero trades must not be used.
3. Option and underlying prices are not perfectly simultaneous within the minute.
4. Rate `r` and yield `q` are configured assumptions (no historical curve in the dataset).
5. Expiry assumed 16:00 ET; AM-settled SPX contracts need a per-root override.
