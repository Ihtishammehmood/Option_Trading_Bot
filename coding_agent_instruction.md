# Coding Agent Prompt — Implement WSO v2.7 in the Trading Bot

You are the lead engineer responsible for implementing the client's **WSO v2.7 Operating Rules & Technical Specification** in the trading-bot project. Your task is to deliver a working implementation of the specified changes, validate it with tests and historical backtesting, and prepare it for the required signals-only production verification.

Treat this prompt as the implementation brief. The client specification defines the required trading behavior and release acceptance criteria. The existing codebase is available as implementation material, not as a constraint on how the work must be done.

## 1. Mission and engineering authority

Implement all WSO v2.7 requirements described below. You have full technical freedom to change the codebase in whatever way is necessary to meet them. You may refactor, replace, reorganize, add, or remove code, modules, services, dependencies, configuration, data models, storage, interfaces, and architectural components. You may substantially rebuild parts of the application where that is the best way to achieve correct and maintainable behavior.

Do not limit the solution to small patches merely to preserve the current implementation. Do not assume that the current architecture, framework, language, module boundaries, or design decisions must remain unchanged. Make the necessary changes to produce a correct, testable, auditable WSO v2.7 system.

At the same time, distinguish between:
- **Rules explicitly specified by the client:** implement them as written.
- **Parameters not specified by the client:** do not invent trading values or silently choose behavior that changes trading risk. Reuse a clearly established, client-approved setting already present in the project when appropriate. If no approved value exists, isolate the missing parameter, document the exact decision needed, and continue implementing all independent requirements that do not depend on it.

Do not claim a requirement is complete unless it is implemented and supported by tests or other verifiable evidence. Do not use live broker order placement during development, tests, backtests, or production verification.

## 2. Non-negotiable operating mode and safety

The bot must operate in **SIGNAL-ONLY mode**:

- It may calculate, evaluate, publish, and manage signal records and lifecycle notifications.
- It must not place, transmit, modify, or cancel broker orders.
- Broker order placement must be blocked at both the application layer and any relay/integration layer capable of reaching a broker.
- This restriction applies to entry and exit actions. Exit conditions update the signal lifecycle and generate the required alerts/logs; they must not submit broker orders.
- Keep the system in manual-execution mode throughout historical testing and the live verification period.

All indicator calculations and directional decisions must use **closed bars only**. Never use forming bars, future data, look-ahead values, or data that was not available at the decision timestamp.

Every candidate evaluation—including candidates that are allowed, blocked, or routed to WATCH—must be auditable. Telegram alerts and structured logs must preserve the exact bias states, indicator values, slopes, closed-bar timestamps, routing decisions, outcomes, and reason codes required below.

## 3. Remove legacy directional filters

Remove the legacy `4H` trend-alignment and VWAP-based directional filters from all active v2.7 behavior, including:

- Bias calculations.
- Expiry routing and conflict resolution.
- Candidate eligibility and hard-gate decisions.
- Composite scoring and ranking.
- Any shared helper, default, fallback, or indirect dependency that could still alter a live candidate's decision.

Neither `4H` nor VWAP may allow, block, rank, score, or otherwise influence a production v2.7 signal.

Keep the legacy filters only as isolated historical variables for the required ablation study. They must not be reachable from the live production decision path. Run separate tests to measure the effect of removing the `4H` and VWAP filters.

## 4. Update the active market universe

Use this exact active equity universe of 15 symbols:

`NVDA`, `AAPL`, `MSFT`, `GOOGL`, `AMD`, `AVGO`, `MU`, `CRM`, `CRWD`, `META`, `MSTR`, `PLTR`, `AMZN`, `INTC`, `TSLA`.

Remove these symbols from the active universe:

`NOW`, `MRVL`, `SNDK`, `IBM`, `LLY`, `QCOM`, `ORCL`.

Use these index/ETF instruments:

`SPX`, `SPY`, `QQQ`.

Additional symbol handling:

- `VIX` is for market-volatility context only. Do not treat it as a directional trading symbol in the active allowlist.
- Exclude `NDX`.
- Ensure data ingestion, candidate generation, options lookup, ticker validation, alerts, and logs use canonical ticker symbols. Do not emit malformed aliases such as `OOO` instead of `QQQ`.
- `MSTR` is identified as high-risk and rated `70/100`.
- Newly added, unrated `AMZN`, `INTC`, and `TSLA` require strict liquidity, spread, and tier-eligibility guardrails.
- The specification does not state numerical special limits for these four symbols. Use established client-approved project settings if available; otherwise document the precise missing values rather than inventing them.

## 5. Market-data, options-data, and calendar behavior

### Underlying bars

Use the Interactive Brokers `ib_async` interface for underlying market data. Ingest 5-minute bars and construct the required higher timeframes:

`5m`, `15m`, `1H`, `1D`, `1W`, `1M`.

Provide these bars for the active equities and `SPX`, `SPY`, and `QQQ`; include `VIX` for volatility context only.

A stale or missing underlying feed must route the affected symbol/candidate to:

- Status: `WATCH`
- Reason: `DATA_UNAVAILABLE`

Do not calculate a tradable bias from stale or missing data.

### Options chain and Greeks

Use the ThetaData Local Terminal at `127.0.0.1:25503` for options data, including:

- NBBO bid and ask.
- Implied volatility.
- Greeks, including delta.
- Open interest.
- Intraday volume.
- Options trade flow.

Reject invalid, missing, stale, crossed, or too-wide quotes cleanly. A contract with invalid quote data must never be selected or used in CTG calculations.

### Events and trading calendar

Maintain event and market-calendar data using the sources/interfaces identified by the client:

- `events.csv`.
- BLS CPI schedule.
- FOMC calendar.
- Nasdaq / `yfinance` earnings information.
- `pandas_market_calendars` for market sessions and holidays.

Use the event information to enforce earnings, CPI, and FOMC blackout rules and expected-move adjustments. The exact blackout windows and expected-move adjustment formula are not specified; use already approved project settings or list the missing values for client clarification. Do not invent blackout durations or adjustment coefficients.

All market-session logic must use the `America/New_York` timezone and account for daylight-saving time and market holidays.

## 6. Implement the six v2.7 timeframe bias calculations

The only active v2.7 bias timeframes are:

`1M`, `1W`, `1D`, `1H`, `15m`, `5m`.

Evaluate each timeframe using its last two **closed** bars:

- `t-1`: most recently closed bar.
- `t-2`: immediately preceding closed bar.
- For a moving average `M`, calculate slope as `delta_M = M[t-1] - M[t-2]`.

Each timeframe must resolve to exactly one state:

`BULLISH`, `BEARISH`, or `NEUTRAL`.

Implement the following formulas exactly:

| Timeframe | Indicator | BULLISH condition | BEARISH condition | Minimum history and fallback |
|---|---|---|---|---|
| `1M` | SMA 10 | `C[t-1] > SMA10[t-1]` and `delta_SMA10 > 0` | `C[t-1] < SMA10[t-1]` and `delta_SMA10 < 0` | At least 11 closed monthly bars. Otherwise `NEUTRAL`, reason `FALLBACK_INSUFFICIENT_HISTORY`. This fallback must never block intraday setups. |
| `1W` | EMA 20 | `C[t-1] > EMA20[t-1]` and `delta_EMA20 > 0` | `C[t-1] < EMA20[t-1]` and `delta_EMA20 < 0` | At least 21 closed weekly bars. Otherwise `NEUTRAL`, reason `FALLBACK_INSUFFICIENT_HISTORY`. |
| `1D` | EMA 9 and EMA 21 | `C[t-1] > EMA9[t-1] > EMA21[t-1]` and `delta_EMA9 > 0` | `C[t-1] < EMA9[t-1] < EMA21[t-1]` and `delta_EMA9 < 0` | At least 22 closed daily bars. Otherwise `NEUTRAL`, reason `FALLBACK_INSUFFICIENT_HISTORY`. |
| `1H` | EMA 20 | `C[t-1] > EMA20[t-1]` and `delta_EMA20 > 0` | `C[t-1] < EMA20[t-1]` and `delta_EMA20 < 0` | At least 21 closed hourly bars. Otherwise `NEUTRAL`, reason `FALLBACK_INSUFFICIENT_HISTORY`. `1H` is informational only. |
| `15m` | EMA 20 | `C[t-1] > EMA20[t-1]` and `delta_EMA20 > 0` | `C[t-1] < EMA20[t-1]` and `delta_EMA20 < 0` | At least 21 closed 15m bars. Otherwise affected intraday routes go to `WATCH`, reason `FALLBACK_MISSING_15M`. |
| `5m` | EMA 9 and EMA 21 | `C[t-1] > EMA9[t-1] > EMA21[t-1]` and `delta_EMA9 > 0` | `C[t-1] < EMA9[t-1] < EMA21[t-1]` and `delta_EMA9 < 0` | At least 22 closed 5m bars. Otherwise affected early-entry routes go to `WATCH`, reason `FALLBACK_MISSING_5M`. |

For all timeframes, every condition not explicitly defined as bullish or bearish is `NEUTRAL`. This includes:

- Zero moving-average slope.
- Mixed price-versus-average and slope direction.
- Price on the wrong side of the average for the slope direction.
- Non-aligned EMA 9 / EMA 21 ordering.
- Price inside or crossing the EMA pair.
- Flat or opposing slope.

For the dual-EMA rules on `1D` and `5m`, the slope used in the rule is the slope of **EMA 9**. Do not substitute EMA 21 or a combined slope.

Treat `delta_M = 0` as neutral exactly. Do not use an epsilon or rounding tolerance to turn a zero slope into bullish or bearish.

### Multi-session warm-up

Carry closed `5m`, `15m`, and `1H` bars continuously across prior regular trading sessions. Do not reset these histories at each session open. The required 21 closed `15m` bars and 22 closed `5m` bars must be available at the `09:30 America/New_York` open whenever prior-session history provides them. Only closed bars count toward warm-up.

## 7. Implement expiry buckets and setup evaluation timing

Support and evaluate all four expiry buckets independently:

| Bucket | Target DTE | Setup trigger | Governing bias behavior |
|---|---:|---|---|
| `0DTE` | `0` | Early trigger on a closed `5m` bar or confirmed trigger on a closed `15m` bar | `15m` and `5m` alignment are mandatory. Aligned `1D` is allowed. Opposing `1D` routes to `WATCH` / `CONFLICT_1D_BIAS`. Neutral `1D` may pass only at the elevated score threshold (`80` Trend/Expansion; `85` Range/Event). `1H` is `INFO_ONLY`. |
| `1-Day` | `1` | Confirmed closed `15m`; early closed `5m` entry is also allowed | Aligned `1D` is allowed. Opposing `1D` routes to `WATCH` / `CONFLICT_1D_BIAS`, except for the qualified E3 reversal exception. Early `5m` entries require aligned `15m` and `5m`. On confirmed `15m` entries, `5m` is timing context unless `require_5m_on_15m_confirm: true`. `1H` is `INFO_ONLY`. |
| `1-Week` | `3–7` | `15m` trigger using `1W` / `1D` trend pair | `1W` and `1D` must align, or `1W` may align while `1D` is neutral at the elevated score threshold. `1M` is not required. Conflict routes only this bucket to `WATCH` / `CONFLICT_HTF_BIAS`. `1H` is `INFO_ONLY`. |
| `1-Month` | `20–35` | `1D` / `15m` entry using `1M` / `1W` trend pair | `1M` and `1W` must align, or `1M` may be neutral while `1W` and `1D` align. Conflict routes only this bucket to `WATCH` / `CONFLICT_HTF_BIAS`. `1H` is `INFO_ONLY`. |

Timing requirements:

- Confirmed setup triggers evaluate on closed `15m` bars at `:00`, `:15`, `:30`, and `:45`, beginning at `09:45 New York time`.
- Early momentum entries evaluate on the first closed `5m` bar that meets the engine trigger. Use the latest closed `15m` bar as the intraday bias anchor.
- `1m` is excluded from v2.7 scope.
- Enforce the `0DTE` new-entry cutoff at `14:30 New York time`.
- Apply the regular session window of `09:30–16:00 America/New_York`.

Strike-tier requirements:

- For `0DTE` and `1-Day`, remove any fixed ATM or ITM preference. A qualifying `ITM`, `ATM`, or `OTM` contract may be selected when strategy, liquidity, spread, CTG, and risk checks all pass.
- OTM eligibility remains subject to the consecutive-stop circuit breaker described below.
- For `0DTE` confirmed `15m` entries, `5m` alignment is mandatory. If `5m` opposes the candidate, route it to `WATCH` with `CONFLICT_5M_BIAS`.
- For confirmed `15m` entries in `1-Day`, `1-Week`, and `1-Month`, `5m` is context/timing only unless `require_5m_on_15m_confirm` is set to `true`.
- The specification describes the behavior when `require_5m_on_15m_confirm` is true but does not provide its configured value. Use an established project/client value if one exists; otherwise raise it as a clarification item.

## 8. Implement independent two-group conflict resolution

Evaluate Group A and Group B independently. A conflict in one group must not silently suppress a valid candidate belonging to the other group. For each expiry bucket, preserve the route decision and explicit reason code.

### Group A — same-day / intraday (`5m`, `15m`, `1D`)

Controls `0DTE` and `1-Day`:

- Candidate direction is `LONG` or `SHORT`, following the existing strategy direction convention. The specification describes `LONG` as bullish call / put-credit and `SHORT` as bearish put / call-credit; preserve the project's actual strategy mapping where applicable.
- `15m` must match the candidate direction.
- `5m` must also match for early `5m` entries and all `0DTE` setups.
- If `15m` or a required `5m` opposes the candidate, route `0DTE` and `1-Day` to `WATCH` with `CONFLICT_INTRADAY_BIAS`.
- If `1D` opposes the candidate, route both buckets to `WATCH` with `CONFLICT_1D_BIAS`, except for a qualifying `1-Day` E3 reversal exception.
- Do not let a Group A conflict prevent Group B evaluation for `1-Week` or `1-Month`.

### Group B — weekly / monthly (`1W`, `1M`, with `1D` as specified)

Controls `1-Week` and `1-Month`:

**1-Week**

- Governing pair: `1W` + `1D`.
- `1M` is not required.
- Pass when `1W` and `1D` align with the candidate, or when `1W` aligns and `1D` is neutral at the elevated score threshold.
- If `1W` or `1D` opposes the candidate, route only the `1-Week` bucket to `WATCH` with `CONFLICT_HTF_BIAS`.

**1-Month**

- Governing pair: `1M` + `1W`.
- Pass when `1M` and `1W` align with the candidate, or when `1M` is neutral while `1W` and `1D` align.
- If `1M` or `1W` opposes/disagrees with the candidate, route only the `1-Month` bucket to `WATCH` with `CONFLICT_HTF_BIAS`.

Group B conflicts must never suppress otherwise valid `0DTE` or `1-Day` candidates.

### 1H informational context

Calculate the `1H` EMA 20 bias and attach it to every applicable alert and decision record as `INFO_ONLY`. It must not act as an allow/block directional gate.

### 1-Day E3 reversal exception

An opposing `1D` bias may be overridden only for Engine `E3` reversal candidates in the `1-Day` bucket. Apply the exception only when every condition below is satisfied:

1. The E3 reversal trigger fires on a confirmed closed `15m` bar, or on an early closed `5m` trigger with aligned `15m` bias.
2. `15m` EMA 20 confirms the reversal direction.
3. Candidate score is at least `85`.
4. The selected contract passes liquidity, spread, and CTG gates. Any otherwise qualifying tier may be used.
5. The alert and structured log contain `override_applied: "E3_1D_REVERSAL_EXCEPTION"`.

Never apply this exception to another engine or expiry bucket.

## 9. Implement the specified signal-engine behavior

Apply the v2.7 requirements to the corresponding engines. You may change engine internals or replace components as needed to implement the behaviors correctly.

- **E1 — Trend / Momentum & Pullback:** implement directional trend continuation and structured pullback-to-EMA 20 entries after a confirmed bias shift. The refinement is intended to reduce late-breakout chasing and stop-outs.
- **E2 — Breakout / Breakdown + Retest:** support opening-range and key-level breakouts with volume confirmation and retest watchlist tracking. This is the primary volume-generating engine and must be subject to the v2.7 bias gates.
- **E3 — Exhaustion Reversal:** detect mean-reversion candidates at stretched intraday extremes. Require explicit `15m` / `5m` confirmation and tighter invalidation stops. Apply the `1-Day` E3 reversal exception only as specified above.
- **E4 — Volatility Squeeze / Compression:** this engine is active on the live server but gated. Require strict v2.7 multi-timeframe bias alignment and a higher score cutoff before alerting. The exact additional score cutoff is not stated; use an approved project setting or request clarification.
- **E5 — Options Flow Alignment:** use unusual sweep/block volume and net-delta flow to confirm directional underlying momentum.
- **E6 — Post-event drift:** the described module is intended to isolate CPI/FOMC/earnings IV-crush effects.
- **E7 — Defined-risk spreads:** the described module supports defined-risk credit/debit spreads for elevated IV Rank.

The specification labels E6/E7 as modular/phased and does not provide their full trigger/parameter definitions. Do not invent strategy rules or assume a new live activation. Implement or retain these capabilities according to the approved project requirements and identify missing inputs where necessary.

## 10. Regime scoring and hard gates

### Regime score

- Produce a final score on a `0–100` scale.
- Renormalize the active scoring axes when applicable so the final score remains on the stated scale.
- Required minimum score:
  - `80` for Trend/Expansion regimes.
  - `85` for Range/Event regimes.
- Where a routing rule permits neutral `1D`, apply the elevated threshold: `80` Trend and `85` Range.
- The specification mentions a configurable `+5` score-bump ablation flag. Keep this available as an isolated test/ablation setting. Do not silently add `+5` to the production thresholds; the document does not clearly define how this flag combines with the stated `80/85` production cutoffs. Obtain clarification before enabling an additive production interpretation.
- Track directional `PUT` / `CALL` outcomes before applying any directional quota. The quota values are not specified.

The exact score axes, weights, and regime-classification formula are not given in the specification. Use established approved project definitions where available; otherwise isolate these as unresolved configuration/clarification items. Do not invent weights and present them as client-specified.

### Hard gates G01–G14

Update the hard-gate layer so that the full gate set enforces these stated controls:

- US regular market window: `09:30–16:00 America/New_York`.
- `0DTE` entry cutoff: `14:30 America/New_York`.
- Active ticker/instrument allowlist from Section 4.
- Earnings, FOMC, and CPI blackout rules.
- Minimum option open interest: `250` contracts.
- Minimum intraday option volume: `50` contracts.
- Maximum relative bid/ask spread, calculated as `(ask - bid) / mid`:
  - `0DTE`: `<= 8%`.
  - `1-Day`, `1-Week`, `1-Month`: `<= 15%`.
- ITM / ATM / OTM delta eligibility bounds.
- Duplicate-signal and cooldown suppression.

The client identifies the hard-gate range as `G01–G14` and `G09` as CTG, but does not provide the individual mapping/conditions for every gate or numerical tier delta boundaries. Use clearly established approved gate mappings and delta ranges where available. Do not fabricate missing mappings or values. Record any missing required mapping/value as a clarification item.

### Option quote validity

Before contract selection and before using a quote in CTG, require all of:

- `bid > 0`.
- `ask > bid`.
- `quote_age <= 5 seconds`.

Reject a contract if quotes are missing, stale, crossed, invalid, or outside the applicable spread limit. Quote rejection must produce a structured decision/reason and must not silently fall back to stale data.

## 11. Implement CTG valuation — G09

Calculate expected option gain `G` at the underlying Target 1 and expected option loss `L` at the underlying stop. Use Black-Scholes repricing through the `bs_reprice` pricing path or an equivalent validated implementation.

The valuation must:

- Model entry at the live option ask, or at a conservative mid plus slippage.
- Model target and stop exits at the option bid.
- Deduct half-spread entry/exit slippage and commissions.
- Account for theta decay once over horizon `H`.
- Avoid double-counting theta when repricing already reduces the remaining time to expiry.
- Apply an adverse implied-volatility shock.
- Validate American-style early-exercise boundaries, particularly for deep-ITM equity options.
- Calculate net reward-to-risk as `G / L` and require `G / L >= 1.50`.
- Calculate breakeven underlying move `xbe` and require `xbe <= 0.85 * EMH`.

A contract that fails either CTG condition must not be selected for an alert.

The specification does not state the adverse IV-shock size, EMH formula, commission schedule, all pricing parameters, or exact American-exercise validation parameters. Use approved settings when present; otherwise document those specific inputs as unresolved. Do not fabricate them.

## 12. Contract selection and risk rules

Every candidate that passes bias routing and engine logic must pass the contract-selection and risk gates before an alert is issued.

### Liquidity and spread

Require:

- Live, valid quote: `bid > 0`, `ask > bid`, and quote age no more than 5 seconds.
- Open interest of at least `250` contracts.
- Intraday option volume of at least `50` contracts.
- Relative spread `(ask - bid) / mid` no greater than `8%` for `0DTE` and `15%` for the other expiry buckets. Treat these as the starting caps; tighten them only when historical backtesting demonstrates improved net results.
- CTG net reward-to-risk of at least `1.50` and breakeven move `xbe <= 0.85 * EMH`.

### Percentage-based risk; no fixed dollar stops

Do not use fixed-dollar position-risk sizing or fixed-dollar premium-stop caps. Use percentage premium stops by tier:

- ITM: `30%` premium loss.
- ATM: `40%` premium loss.
- OTM: `50%` premium loss.

Maintain underlying invalidation stops as a separate exit condition. Evaluate returns, expectancy, drawdown, and trade profitability as percentage return per trade, not fixed dollar P&L.

### Expiry/tier summary

| Expiry bucket | Eligible tiers | Spread cap | Premium stop | EOD treatment |
|---|---|---:|---|---|
| `0DTE` | ITM, ATM, OTM; no fixed preference | `8%` | ITM `30%`, ATM `40%`, OTM `50%`; also apply early 0DTE exit monitoring | Mandatory 15:45 NY EOD close; subject to 14:30 new-entry cutoff |
| `1-Day` | ITM, ATM, OTM; no fixed preference | `15%` | ITM `30%`, ATM `40%`, OTM `50%` | Mandatory 15:45 NY EOD close when remaining DTE `<= 7` |
| `1-Week` | ITM, ATM, OTM | `15%` | ITM `30%`, ATM `40%`, OTM `50%` | Mandatory 15:45 NY EOD close when remaining DTE `<= 7` |
| `1-Month` | ITM, ATM, OTM; CTG must pass | `15%` | ITM `30%`, ATM `40%`, OTM `50%` | Exempt while remaining DTE `> 7`; close at 15:45 NY when remaining DTE `<= 7` |

OTM may be excluded temporarily by the consecutive-stop circuit breaker.

## 13. Early 0DTE stop monitoring and exit telemetry

For active 0DTE signals, monitor closed underlying bars and valid live option quotes. The first of the following conditions to occur triggers the corresponding signal exit event:

1. Underlying price reaches or crosses the underlying stop: `EARLY_0DTE_UNDERLYING_STOP`.
2. A valid option bid reaches or falls below the tier-based contract loss threshold: `EARLY_0DTE_BID_STOP`.

For the option-bid condition, the quote must be non-zero, non-crossed, current, and within the spread/staleness bounds. Keep the 15m bar-close stop as a secondary exit route.

For every stop alert, record:

- `alert_trigger_price`
- `subsequent_available_price`
- `price_diff_pct`
- `exit_latency_ms`
- Canonical ticker validation result

Since the system is signal-only, these stop conditions must update the signal state and produce alerts/logs; they must not send broker orders.

## 14. Implement drawdown, session-loss, and OTM circuit breakers

### Strategy drawdown

- Track drawdown using bid exits over rolling trades.
- When a strategy breaches `35.0%` capital drawdown over `30` rolling trades, automatically transition that strategy from passive `WARN MODE` to `WATCH`.
- Use reason code `DRAWDOWN_35PCT_30TRADES`.
- In parallel ablation logs, also evaluate `25.0%` drawdown over `20` rolling trades. This is a test threshold, not the stated production trigger.

### Bot-wide session loss

- Track cumulative realized/marked session return across both closed and active signals.
- At `-150%` cumulative trade return, route all new alert generation to `WATCH` for the remainder of that trading day.
- Use reason `CIRCUIT_BREAKER_SESSION_LOSS`.
- Continue monitoring and managing existing active signals; do not stop lifecycle monitoring.

### OTM consecutive-stop suspension

- After `3` consecutive stop-outs, suspend new OTM alerts immediately.
- Use reason `OTM_SUSPENDED_CONSECUTIVE_STOPS`.
- Continue permitting otherwise qualifying ITM and ATM candidates.
- Resume OTM eligibility after either:
  - `2` consecutive non-stopped / T1+ closed trades; or
  - the next regular trading session open at `09:30 America/New_York`.
- Emit/log `OTM_RESUMED` when eligibility resumes.

## 15. Signal lifecycle and end-of-day handling

Maintain the signal lifecycle:

`SENT -> ACTIVE -> CLOSED`

Track at least these lifecycle events:

- `T1_HIT`
- `T2_HIT`
- `INVALIDATED`
- `TIMEOUT`
- `PREMIUM_STOP`

`PREMIUM_STOP` must use the tier-based percentage stop, not a fixed-dollar value.

At **15:45 America/New_York**, close every active signal/contract with remaining DTE `<= 7`. Use exact exit reason:

`EOD_CLOSE_1545_LE_7DTE`

This includes eligible `0DTE`, `1-Day`, and `1-Week` contracts, and any `1-Month` contract whose remaining DTE is `<= 7`. A `1-Month` contract with more than 7 DTE is exempt from that day's EOD close.

Use the project's established DTE calculation convention unless the client provides a different one. Ensure EOD processing uses the actual New York session date/time and does not rely on the machine's local timezone.

Do **not** move stops to breakeven after `T1_HIT` in baseline production behavior. Test post-T1 breakeven stop adjustment only in a separate isolated ablation. The client cites an October–November replay of 1,046 trades in which this change reduced average return by about 0.7 percentage points and win rate by about 6 percentage points; do not enable it by default.

## 16. Telegram alert and structured audit requirements

Update Telegram messages and structured JSON/CSV logs so that **every candidate evaluation** is represented, including allowed, blocked, and WATCH candidates. The record must include, where applicable:

### Candidate and contract identity

- `SIGNAL_ID`.
- Canonical ticker.
- Engine.
- Direction (`LONG` / `SHORT`).
- Final score and regime.
- Expiry bucket and expiry date.
- Tier (`ITM`, `ATM`, `OTM`).
- Selected option contract.
- Bid and ask.

### Full bias snapshot

For all six timeframes (`1M`, `1W`, `1D`, `1H`, `15m`, `5m`), record:

- Bias state.
- Indicator name and calculated value(s).
- Latest closed-bar price.
- Moving-average value(s).
- Relevant moving-average slope(s).
- Closed-bar timestamp.
- Allow/block/watch/info-only result and reason code, where applicable.
- Any missing-history fallback reason.

For `1D` and `5m`, identify that the directional slope is based on EMA 9.

### Routing and trade levels

- Per-bucket route decisions for `0DTE`, `1-DAY`, `1-WEEK`, and `1-MONTH`.
- `ALLOW`, `BLOCK`, `WATCH`, or `INFO_ONLY` outcome for each relevant evaluation.
- All applicable conflict and hard-gate reason codes.
- Entry zone.
- Underlying stop.
- Target 1 and Target 2.
- Tier-based premium-stop percentage.
- Scheduled EOD exit time/reason when applicable.
- Applied override, including `override_applied: "E3_1D_REVERSAL_EXCEPTION"`.

### Lifecycle and stop telemetry

- Every lifecycle transition.
- `T1_HIT`, `T2_HIT`, `PREMIUM_STOP`, `TIMEOUT`, and `INVALIDATED` outcomes.
- Early 0DTE exit reason and the price/latency fields in Section 13.
- Every WATCH/block reason, including data unavailable, conflicts, circuit breakers, and contract rejection reasons.

Use normalized event names, consistent field names, and canonical tickers. The client's sample on page 9 of the source specification is the expected level of detail and general structure for `BIAS_SNAPSHOT`; its example market values are illustrative and must not be hard-coded.

## 17. Historical backtesting and mandatory acceptance gate

Before production deployment, run a historical comparison covering:

1. Baseline / before behavior without v2.7 bias rules.
2. Updated behavior with v2.7 bias rules.
3. Isolated ablation tests for removing the legacy `4H` filter.
4. Isolated ablation tests for removing the legacy VWAP filter.
5. An isolated post-`T1` breakeven-stop ablation, separate from baseline v2.7 behavior.

Measure and report at minimum:

- Signal count.
- Percentage profitability per trade.
- Results by expiry bucket: `0DTE`, `1-Day`, `1-Week`, `1-Month`.
- Results by tier: `ITM`, `ATM`, `OTM`.
- Percentage return per trade and relevant expectancy/risk metrics.
- Any effect of the legacy `4H` and VWAP removals, reported separately.

Use consistent historical data, execution assumptions, transaction-cost handling, contract-selection rules, and evaluation windows across comparable test variants. Prevent look-ahead bias and use only data available at each historical decision timestamp. Clearly identify data gaps and assumptions.

### Binding acceptance criterion

For **each individual expiry bucket**, v2.7 bias rules must improve both:

1. The number of signals; and
2. Percentage profitability per trade.

If either metric does not improve for any expiry bucket, the historical acceptance gate has failed. Adjust the implementation/rules and rerun the historical comparison. Do not proceed to production deployment until every expiry bucket passes both measures.

Do not conceal a bucket-level failure with an aggregate result across all buckets. Report each bucket and tier separately.

## 18. Production deployment and live verification

The client specification calls for written approval of the v2.7 specification and aligned delivery milestones before implementation/code freeze, and production deployment only after the historical acceptance gate passes. Treat these as project governance/release conditions; they do not constrain the technical approach or codebase modifications needed to implement the approved requirements.

After the required approval and successful historical acceptance:

- Deploy the v2.7 codebase to the client's production server.
- Run for at least **7 calendar days**, covering at least **5 full US trading sessions**.
- Keep the system in signal-only mode for the entire run, with broker order placement blocked at both application and relay levels.
- Deliver all Telegram alerts.
- Deliver complete structured candidate-evaluation and decision logs.
- Deliver signal lifecycle outcomes, including 15:45 NY EOD closes for eligible contracts.
- Verify behavior against the applicable requirements in this prompt and the source specification.

## 19. Unspecified client parameters — identify, do not fabricate

The source specification does not provide the following details. Search the project for clearly established client-approved values/configurations. If none exist, record the exact missing item and the implementation point that depends on it. Continue with the rest of the work wherever possible.

1. Individual mapping and exact conditions for each hard gate `G01–G14`, other than identifying `G09` as CTG.
2. Numerical delta bounds defining ITM, ATM, and OTM.
3. Exact stricter liquidity, spread, and tier restrictions for `MSTR`, `AMZN`, `INTC`, and `TSLA`.
4. Exact earnings, CPI, and FOMC blackout windows.
5. Expected-move adjustment formula.
6. Score axes, weights, and precise regime-classification formula.
7. How the optional `+5` score-bump ablation interacts with the stated `80/85` production thresholds.
8. Whether `require_5m_on_15m_confirm` is enabled for confirmed `15m` entries in `1-Day`, `1-Week`, and `1-Month`.
9. Route/reason-code behavior for insufficient higher-timeframe history, particularly when `1D`, `1W`, or `1M` is neutral due to insufficient history and a route depends on it.
10. CTG parameters not specified in the source, including adverse IV shock size, EMH calculation, commission schedule, and American-exercise validation parameters.
11. Directional quota values, if quotas are to be applied after PUT/CALL outcome tracking.
12. Engine-specific trigger definitions, target values, timeout values, and underlying-stop values not included in the source specification.
13. E4's exact higher score cutoff.
14. Any strategy-specific settings required to make the E3 tighter invalidation stop deterministic.
15. Reason-code precedence when an opposing 5m bias blocks a 0DTE candidate: the confirmed-entry rule names `CONFLICT_5M_BIAS`, while the two-group conflict section names `CONFLICT_INTRADAY_BIAS` for a required 5m conflict. Use an established client-approved convention if one exists; otherwise raise this specific precedence question rather than silently choosing one.

Do not stop work on unrelated requirements because one of these parameters is unresolved. Implement all fully specified behavior, use approved existing configuration where it can be established, and produce a clear list of only the unresolved decisions.

## 20. Required working process

Carry out the engineering work in a disciplined, verifiable sequence:

1. **Understand the project:** examine the source code, configuration, data interfaces, persisted data, existing strategy logic, runtime/deployment setup, and current test coverage. Map existing functionality to each requirement in this prompt. This is discovery, not a restriction on subsequent changes.
2. **Build the implementation plan:** identify required code/data/configuration changes and dependencies. Mark which requirements are fully specified and which depend on missing client parameters.
3. **Implement the v2.7 behavior:** make all necessary changes across the codebase. Do not leave a required rule as a comment, pseudocode, or documentation-only item.
4. **Add or update automated tests:** test indicator math, closed-bar handling, warm-up history, timezone/session boundaries, routing, conflict isolation, E3 exception, quote validation, CTG, hard gates, tier stops, circuit breakers, lifecycle events, EOD close, canonical symbols, and signal-only enforcement.
5. **Run validation:** execute unit, integration, regression, and relevant historical tests. Fix failures rather than merely reporting them. Ensure tests cannot place real broker orders.
6. **Run the historical acceptance study:** compare the required variants and evaluate the binding bucket-by-bucket gate. Produce reproducible metrics and evidence.
7. **Prepare deployment and verification:** after required approval and acceptance, deploy and perform the 7-calendar-day / 5-session signals-only verification. Keep all broker order-routing blocks in force.
8. **Report completion accurately:** separate completed items, tested items, blocked items, and client clarifications. Never describe an untested or unavailable component as verified.

## 21. Required final deliverables

Provide the following deliverables:

1. **Updated working codebase** implementing WSO v2.7 requirements.
2. **Automated tests** covering the behaviors listed in Section 20, with results.
3. **Configuration and migration changes** needed for the new universe, rules, fields, and lifecycle tracking.
4. **Historical backtest and ablation report** with reproducible methodology, per-bucket and per-tier metrics, and a clear pass/fail result for the binding acceptance gate.
5. **Sample Telegram alerts** and **sample structured JSON/CSV records** demonstrating the full bias snapshot, routing outcomes, reasons, and lifecycle details.
6. **Unresolved client-parameter list** containing only details that cannot be established from the specification or approved project configuration.
7. **Deployment and live-verification evidence**, including the dates/sessions covered, alert/log outputs, lifecycle outcomes, EOD-close validation, and confirmation that broker order routing remained blocked.
8. **Implementation summary** describing the material codebase changes and how each major client requirement is satisfied.

## 22. Definition of done

The work is complete only when:

- All explicit WSO v2.7 rules in this prompt are implemented.
- Legacy `4H` and VWAP filters no longer influence active production decisions.
- The updated market universe and data handling are correct.
- All six closed-bar bias calculations and warm-up behaviors are tested.
- All four expiry buckets route independently using the required group logic.
- The E3 exception works only for qualifying `1-Day` E3 reversals.
- Applicable engines, score thresholds, hard gates, quote checks, CTG, tier stops, early 0DTE exits, circuit breakers, lifecycle transitions, and EOD rules are implemented and tested.
- Every candidate evaluation is captured in structured audit logs with the required bias snapshot and reason codes.
- Signal-only operation is enforced at both application and relay layers; no broker order can be placed.
- Historical backtesting satisfies the binding acceptance criterion for every expiry bucket, or the failure is clearly reported and production deployment remains unapproved.
- The required live verification has been completed after acceptance and approval, with full logs and lifecycle evidence.
- All unresolved parameters are clearly identified without being silently guessed.

Start by examining the project and then proceed with the work. Use your engineering judgment and full technical freedom to deliver the required behavior; the client's trading rules, audit requirements, signal-only safety mandates, and acceptance criteria are the standards the finished system must meet.
