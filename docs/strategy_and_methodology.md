# Strategy, methodology and limitations (Phase 1)

## 1. Pipeline
1m underlying -> causal 5m/15m/1h bars (`src/data/synchronization.py`) -> indicators (`src/indicators`) -> feature frame
(`strategy/equity_analysis.py`) -> regime (`market_regime.py`) -> entry events with rejection reasons (`entry_rules.py`) ->
contract selection on 1m option trade bars (`options/`) -> risk check + sizing (`risk/`) -> Backtrader strategy
(`backtesting/engine.py`) -> bar-based fills -> CSV logs -> reports. The same `build_features`, `compute_regime`,
`evaluate_entries`, `select_contract` and `PortfolioRisk` are what Phase 2 will call; nothing is duplicated.

**Design note (deviation from "indicators in Backtrader"):** indicators are vectorised pandas functions rather than `bt.indicators`,
so backtest and live share one implementation. Backtrader supplies the event loop, feeds (decision clock = 5m bar END) and strategy
lifecycle. Option positions are booked in `OptionsBroker` because Backtrader's broker cannot model multipliers/premium debits.

## 2. Entry rules (all thresholds in `config/*.yaml`)
Regime: SPY **and** QQQ 15m close>EMA20>EMA50 (bull) / mirror (bear); anything else NEUTRAL (no entries). SPX is not an extra vote.
CALL: bullish regime; 15m close>EMA21, close>EMA50, EMA9>EMA21; 5m close>session VWAP; RSI14>50; ADX14>=20; time-of-day RVOL>=1.5;
5m close crosses above PDH or Opening-Range High **and the previous completed close was not already above that level**.
PUT mirrors. Opening range = first 15 min, usable only for bars starting after it ends. No entries after `last_entry_time` (15:30).
RVOL unavailable (insufficient history) => rejected (`rvol_missing_policy: reject`; configurable to skip).
Every breakout event that fails a gate is logged with the FIRST failed gate in `rejected_signals.csv`.

## 3. Contract selection (decision time t, data with bar_end <= t only)
DTE 7-30; |delta| 0.45-0.65 (preferred 0.55); IV <= max_iv; liquidity gates below; ranked by delta distance, recent-range proxy,
cumulative option volume to t, DTE preference, IV vs median. Ranked-lower alternatives and rejection counts are logged.

| Spec filter | Available? | What is actually applied |
|---|---|---|
| Max spread 10% | NO (no bid/ask) | PROXY: (high-low)/vwap of trades in last 5 min <= 30%; disabled spread filter reported as unavailable |
| Quote age 5s | NO | Last trade must be <= 5 minutes old |
| Min OI 500 | NO | Not evaluated (`oi_filter_enabled: false`); cumulative trade count >= 10 used as a proxy |
| Min volume 100 | YES | cumulative option volume up to t |
| Greeks/IV | NO | Black-Scholes **estimates** from last trade (r, q in config). Not exchange Greeks |

## 4. Fills (bar-based, NOT quote replay)
Entry: first completed 1m trade bar starting at/after the signal bar close; price = `entry_basis` (vwap) + max(3%, $0.02) slippage.
Exit: first such bar after the trigger; price = basis - slippage. No trade bar within 5 min => entry cancelled (NO_FILL); exits stay
pending and, if still unfilled at 16:00, are force-closed at last trade minus slippage and flagged in risk_events/data_quality.
Commission $0.65/contract/side. Mark-to-market uses the last trade (can be stale in illiquid contracts).

## 5. Risk and exits
Sizing: `floor(budget / (premium*multiplier + 2*commission))`, budget = min(0.5% equity, remaining 2% open-risk, group cap).
Initial debit is treated as the amount at risk (spec formula). Re-checked at the actual fill price (size can shrink).
Exits (priority): session cutoff 15:55 / expiration, max holding 180m, underlying invalidation (level -/+ 0.5 ATR5m), premium stop -30%,
regime flip against the position, Target 2 (+2.5R), Target 1 (+1.5R, sell 50%), ATR trailing stop on remainder (1.5 ATR5m from best close).
**R is defined as the premium-stop distance (entry x 30%)**, so T1=+45%, T2=+75% of premium. Stops/targets are evaluated on completed
bars (options: bar low/high within the last 5m) and filled on the next bar - gaps through levels fill worse, as in reality.
Portfolio: max 3 positions, 1 per underlying, correlated groups (semis, mega-tech, ...: 1 position, 1% risk each), daily -1.5% and
weekly -3% lockouts (new entries only), 3-loss cooldown (60 min), 15% drawdown halt. Event-risk restrictions are NOT implemented
(no reliable event calendar in the data).

## 6. Integrity controls (each has a test)
Bars usable only at bar_end; HTF bars only once complete; RVOL excludes the current session; PDH/PDL shifted; opening range gated;
option volume cumulative to t only; fills only from bars after the decision; prefix-invariance test (cutting the data at a date
reproduces all earlier signals/orders/trades); deterministic reruns; raw files never modified; duplicates/invalid bars logged.

## 7. Known limitations (read before trusting results)
1. Bar-based fills with an assumed slippage; real spreads in illiquid strikes can be far wider. Treat results as optimistic until
   slippage sensitivity (`sensitivity` command) shows the edge survives 2-3x worse.
2. Greeks/IV are estimates (American exercise ignored, stale last trades, constant r and q).
3. No OI or spread data: liquidity is judged from traded volume only.
4. Survivorship/corporate actions: tickers are today's universe; splits/adjusted deliverables are not modelled - check contract
   symbols around corporate actions.
5. Multiplier (100), r (4%), q are configured assumptions - set them for your period.
6. SPX needs separate treatment (AM/PM settlement, cash-settled European); default 16:00 expiry applies unless overridden.
7. Account size matters: at $100k the 0.5% budget ($500) buys at most one ~$5 contract, so high-priced underlyings are skipped.
8. A positive backtest is not evidence of future profitability.

## 7b. Verification status
All code is tested on a SYNTHETIC dataset in your schema (56 tests). It has NOT been run on your real files in this environment.
Run `inspect-data`, `validate-data`, then a short backtest, and review `data_quality.csv` before trusting any number.
