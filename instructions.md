# instruction.md — WSO v2.7 Implementation Brief (for the Coding Agent)

**Source document:** `WSO_v2_7_Operating_Rules___Technical_Specification_-_Revised_V2.pdf`
**Document ID:** `WSO-SPEC-v2.7-REV` — Status: *For Client Review & Pre-Code Approval*
**Project:** WSO Automated Options Alert System (US options signal bot), **SIGNAL-ONLY** (manual execution; order routing blocked)
**Supersedes:** Legacy v2.6.1 4H & VWAP bias gates (removed)

---

## 0. How to Use This File

1. The PDF specification is the **single source of truth**. This file is a structured, lossless-as-possible translation of it for implementation. If this file and the PDF ever disagree, **the PDF wins**; report the discrepancy.
2. Everything marked **`[SPEC]`** is stated explicitly in the PDF. Everything marked **`[ASSUMPTION – CONFIRM]`** is NOT stated explicitly (gap, ambiguity, or inconsistency in the PDF) — implement it as a **config-driven, clearly-logged default**, never as a silent guess, and surface it to the client (see Section 20).
3. **Never invent numeric parameters** that the spec leaves out (e.g., delta bounds, blackout windows, cooldowns, TIMEOUT duration). Read them from the existing production codebase/config; if absent, stop and ask.
4. The bot is **already deployed and running on the client's production server**. This is an **update of an existing system**, not a greenfield build. First step is repository/config discovery (Section 21, Phase 1).

---

## 1. Hard Stop Conditions & Non-Negotiable Mandates

### 1.1 Approval gate `[SPEC §1, §7.1 Step 1]`
> "Implementation of deliverable code begins only after written client approval of this specification."

- The approval signature block on page 10 (Client / Product Owner; Lead Systems Developer; Name/Signature/Approval Date) is **blank** in the supplied PDF.
- **Before writing any deliverable code, confirm written client approval exists.** If it does not, restrict work to: read-only repo discovery, planning, test-fixture design, and the open-questions list (Section 20). Do not modify production code or deploy anything.

### 1.2 Non-negotiable safety & audit mandates `[SPEC §1]`
1. **Signal-only mode.** Broker order placement is **blocked at both the application level and the relay level.** Add automated tests proving no order-placing call is reachable (e.g., IB connection in read-only mode, order-API wrappers raise/no-op, relay config disables order routing). `[ASSUMPTION – CONFIRM]` exact mechanism: use `ib_async` read-only connect and a guarded order facade.
2. **Closed bars only.** Every indicator calculation uses **closed bars only**. Forming bars and look-ahead data are **strictly prohibited** (applies equally to live and backtest).
3. **Full auditability.** Every Telegram alert **and** every decision-log entry must record: exact bias states, moving-average values, slopes, closed-bar timestamps, and allow/block/info outcomes.

### 1.3 "DO NOT" list (consolidated)
- Do **NOT** use 4H trend or VWAP gating in any active v2.7 bias calculation, expiry routing, or scoring. Legacy v2.6.1 4H/VWAP logic exists **only** as isolated, default-OFF ablation variables for the historical study (§7.1 of PDF).
- Do **NOT** use forming/partial bars or any future data.
- Do **NOT** use an epsilon/tolerance to turn a zero/near-zero slope into BULLISH/BEARISH.
- Do **NOT** include 1-minute (`1m`) bars/logic (excluded from v2.7 scope).
- Do **NOT** include `NDX` (excluded). `VIX` is **volatility context only** (never a tradable/alert symbol).
- Do **NOT** require `1M` for the 1-Week bucket.
- Do **NOT** apply a fixed ATM/ITM strike preference for 0DTE or 1-Day.
- Do **NOT** use fixed-dollar position sizing, dollar stop caps, or dollar P&L metrics. Everything is **percentage (%) return per trade**.
- Do **NOT** enable "move stop to breakeven after T1_HIT" in default production logic (ablation-only).
- Do **NOT** allow malformed/OCR/template ticker aliases (e.g., `OOO` instead of `QQQ`) in alerts or logs.
- Do **NOT** let a Group B (weekly/monthly) conflict suppress an aligned Group A (0DTE/1-Day) alert, nor a 1H reading block anything (INFO_ONLY).
- Do **NOT** go live before the historical acceptance gate passes (Section 15).

---

## 2. Deliverables & Delivery Scope `[SPEC §1, §7.1]`

| # | Deliverable | Gate / Timing |
|---|-------------|---------------|
| (a) | Full **historical backtest**: *before vs. after v2.7 bias rules* (+ isolated legacy 4H and VWAP removal tests) | Must pass **Binding Acceptance Criterion** (Section 15) |
| (b) | **Updated v2.7 code deployed and running on the client's server** | Only after (a) passes |
| (c) | **1-week signals-only live verification run** with complete structured decision logs | ≥7 calendar days **and** 5 full US trading sessions; confirm 100% alignment with PDF Sections 3–7 |

Milestone order: **Spec sign-off → Historical ablation & acceptance gate → Server deploy → 1-week verification.**

---

## 3. Scope Summary

**In scope**
- Multi-timeframe bias engine (6 TFs: `1M, 1W, 1D, 1H, 15m, 5m`)
- Expiry bucket routing (`0DTE, 1-Day, 1-Week, 1-Month`) × moneyness tiers (`ITM, ATM, OTM`)
- Two-group pre-alert conflict resolution (Group A / Group B)
- Signal engines E1–E5 active (E4 gated); E6/E7 modular/phased
- Hard gates G01–G14, CTG gate G09, drawdown/session-loss/consecutive-stop circuit breakers
- Regime scoring thresholds, lifecycle tracking, 15:45 NY EOD close, early 0DTE exits & slippage telemetry
- Alert format + structured JSON/CSV audit logging
- Backtest harness, ablations, acceptance report, deployment, 1-week verification tooling

**Out of scope / removed**
- 4H and VWAP gates (active use), `1m`, `NDX`, order routing, fixed-dollar sizing, default breakeven-after-T1, removed tickers (`NOW, MRVL, SNDK, IBM, LLY, QCOM, ORCL`).

---

## 4. Symbol Universe (October 2026) `[SPEC §2, §6.2]`

**15 equities (allowlist):** `NVDA, AAPL, MSFT, GOOGL, AMD, AVGO, MU, CRM, CRWD, META, MSTR, PLTR, AMZN, INTC, TSLA`
**3 indices/ETFs (allowlist):** `SPX, SPY, QQQ`
**Context only (not tradable/alertable):** `VIX`
**Excluded:** `NDX`; removed equities `NOW, MRVL, SNDK, IBM, LLY, QCOM, ORCL`.

Special-risk handling `[SPEC §2]`:
- `MSTR` — high-risk, rated **70/100**.
- `AMZN`, `INTC`, `TSLA` — newly added, **unrated**.
- These four "inherit **strict** liquidity, spread, and tier-eligibility guardrails." **The PDF gives no numbers.** `[ASSUMPTION – CONFIRM]` Implement a per-symbol override block in config (default = baseline gates) and ask the client for the strict values; do not invent them.

**Canonical ticker validation `[SPEC §2]`:** All alerts/logs must use exact canonical tickers from the allowlist. Implement a validator (reject/normalize-fail on aliases such as `OOO`) executed before any alert/log write; log a validation failure and block the alert.

---

## 5. System Architecture & Data Feeds `[SPEC §2]`

| Subsystem | Source / Interface | Behavior & Fallback |
|-----------|-------------------|---------------------|
| Equity & index bars | Interactive Brokers via **`ib_async`** | Stream **5-minute closed bars**; construct higher-TF **closed** bars: `15m, 1H, 1D, 1W, 1M` for all 15 stocks + `SPX, SPY, QQQ` (+ `VIX` context). **Stale/missing feed → affected symbol route = `WATCH (DATA_UNAVAILABLE)`.** |
| Options chain & Greeks | **ThetaData Local Terminal** at `127.0.0.1:25503` | Live NBBO bid/ask, IV, Greeks, open interest, volume, options trade flow. Missing/wide quotes **fail liquidity gates cleanly** (no exception, logged as gate fail). |
| Macro & earnings events | BLS CPI, FOMC calendar, Nasdaq / `yfinance` | Maintain `events.csv`; market holiday schedule via `pandas_market_calendars`; enforce earnings/macro blackout windows & expected-move adjustments. |
| Alert & audit output | Telegram Bot API; structured **JSON/CSV** logs | Dispatch entry alerts + lifecycle updates (`T1_HIT, T2_HIT, PREMIUM_STOP, TIMEOUT, INVALIDATED`) with canonical tickers; log **every candidate evaluation and every WATCH reason**. |

**Market hours:** US regular trading hours **09:30–16:00 America/New_York**. Use `pandas_market_calendars` for sessions/holidays/early closes. Store timestamps tz-aware (America/New_York for display; keep UTC internally); handle DST.

---

## 6. Bar Construction, Closed-Bar Discipline & Warm-Up

### 6.1 Definitions `[SPEC §3]`
- `t−1` = **most recently closed bar**; `t−2` = the immediately preceding closed bar.
- `C(t−1)` = close of the last closed bar.
- Slope **`ΔM = M(t−1) − M(t−2)`** for the relevant moving average.
- Bias is evaluated deterministically on those last two closed bars.

### 6.2 Closed-bar discipline (critical for live AND backtest)
- A bar is "closed" only when its period has ended. At evaluation time `T`:
  - `5m`/`15m`/`1H`: latest bar with close-time ≤ `T`.
  - `1D`: the **previous completed trading day** (today's daily bar is still forming during RTH).
  - `1W`: the **previous completed week**.
  - `1M`: the **previous completed month**.
- Backtests must replicate this exactly. **Using today's daily/weekly/monthly bar during the session is look-ahead and is a defect.** Build a dedicated "as-of" bar accessor used by both live and backtest code so there is one implementation.
- Add a look-ahead regression test: bias computed at time `T` must be identical whether or not future data exists in the dataset.

### 6.3 Multi-session warm-up `[SPEC §3]`
- Closed intraday bars (`5m, 15m, 1H`) **carry over continuously** across prior regular trading sessions so warm-up requirements are met **at the 09:30 NY open** (not at 14:45 NY).
  - 15m needs ≥21 bars (≈5.25 hrs → would otherwise be ready only at 14:45, after the 14:30 0DTE cutoff).
  - 5m needs ≥22 bars.
- At startup, **backfill** enough history per symbol/timeframe from IB to satisfy minimum-bar requirements (recommended: more than the minimum so EMAs are properly converged). `[ASSUMPTION – CONFIRM]` EMA seeding/warm-length convention (standard recursive EMA, α = 2/(n+1)); it must be identical in live and backtest and documented.
- Use **regular-trading-hours bars** (09:30–16:00). `[ASSUMPTION – CONFIRM]` no extended-hours bars.

### 6.4 Minimum-history table `[SPEC §3]`

| TF | Min closed bars | If insufficient |
|----|----------------|------------------|
| 1M | ≥ 11 monthly | `NEUTRAL (FALLBACK_INSUFFICIENT_HISTORY)`; **never blocks intraday setups** |
| 1W | ≥ 21 weekly | `NEUTRAL (FALLBACK_INSUFFICIENT_HISTORY)` |
| 1D | ≥ 22 daily | `NEUTRAL (FALLBACK_INSUFFICIENT_HISTORY)` |
| 1H | ≥ 21 hourly | `NEUTRAL`; remains `INFO_ONLY` |
| 15m | ≥ 21 (carried over multi-session) | intraday route set to `WATCH (FALLBACK_MISSING_15M)` |
| 5m | ≥ 22 (carried over multi-session) | early-entry route set to `WATCH (FALLBACK_MISSING_5M)` |

`[ASSUMPTION – CONFIRM]` Because 0DTE **requires** 5m alignment, treat missing 5m history as also making the 0DTE route un-evaluable → `WATCH (FALLBACK_MISSING_5M)` for 0DTE (spec text names only the "early-entry route").

---

## 7. Multi-Timeframe Bias Engine `[SPEC §3]`

### 7.1 Rules per timeframe

| TF | Indicator(s) | BULLISH | BEARISH | NEUTRAL |
|----|--------------|---------|---------|---------|
| 1M | SMA 10 | `C(t−1) > SMA10(t−1)` **and** `ΔSMA10 > 0` | `C(t−1) < SMA10(t−1)` **and** `ΔSMA10 < 0` | all other cases (incl. `ΔSMA10 = 0` or mixed side/slope) |
| 1W | EMA 20 | `C > EMA20(t−1)` and `ΔEMA20 > 0` | `C < EMA20(t−1)` and `ΔEMA20 < 0` | all other cases |
| 1D | EMA 9 & EMA 21 | `C(t−1) > EMA9(t−1) > EMA21(t−1)` **and** `ΔEMA9 > 0` | `C(t−1) < EMA9(t−1) < EMA21(t−1)` **and** `ΔEMA9 < 0` | non-aligned EMAs, price inside/crossing EMAs, or flat/opposing slope |
| 1H | EMA 20 | `C > EMA20` and `ΔEMA20 > 0` | `C < EMA20` and `ΔEMA20 < 0` | all other cases |
| 15m | EMA 20 | `C > EMA20` and `ΔEMA20 > 0` | `C < EMA20` and `ΔEMA20 < 0` | all other cases |
| 5m | EMA 9 & EMA 21 | `C > EMA9 > EMA21` and `ΔEMA9 > 0` | `C < EMA9 < EMA21` and `ΔEMA9 < 0` | non-aligned, price inside/crossing, or flat/opposing slope |

### 7.2 Exact tie handling `[SPEC §3]`
- Whenever `ΔM = 0` **or** `C(t−1)` lies on the opposite side of the MA from the slope direction → **strictly `NEUTRAL`**.
- **No epsilon rounding** into BULLISH/BEARISH. Compare with strict `>`/`<` on the computed values (float64, no tolerance, no pre-rounding of the comparison inputs). Unit tests must use exactly-representable values to test equality/tie behavior.
- For dual-EMA TFs (1D, 5m) the slope used is **ΔEMA9 only**; ordering uses `C`, `EMA9`, `EMA21` at `t−1` with strict inequalities.

### 7.3 Reference implementation shape
```python
from enum import Enum
class Bias(str, Enum):
    BULLISH="BULLISH"; BEARISH="BEARISH"; NEUTRAL="NEUTRAL"

def classify_single(c1, ma1, ma2) -> Bias:
    d = ma1 - ma2
    if c1 > ma1 and d > 0: return Bias.BULLISH
    if c1 < ma1 and d < 0: return Bias.BEARISH
    return Bias.NEUTRAL            # includes d == 0 and mixed side/slope

def classify_dual(c1, e9_1, e9_2, e21_1) -> Bias:
    d9 = e9_1 - e9_2
    if c1 > e9_1 > e21_1 and d9 > 0: return Bias.BULLISH
    if c1 < e9_1 < e21_1 and d9 < 0: return Bias.BEARISH
    return Bias.NEUTRAL
```
Each classification returns a **snapshot record** (not just the enum): `tf, indicator, state, close, ma_t1, ma_t2, slope, ema21 (if dual), bar_close_ts, bars_available, fallback_code, role`.

### 7.4 Role of each TF (summary)
- `15m` & `5m`: mandatory alignment gates for 0DTE (and early 1-Day entries).
- `1D`: allow-aligned / WATCH-opposing / elevated-score-if-neutral for 0DTE & 1-Day; governing pair member for 1-Week.
- `1W`: governing pair member for 1-Week and 1-Month.
- `1M`: governing pair member for 1-Month only.
- `1H`: **`INFO_ONLY`** everywhere — attached to every alert and log, never gates.

---

## 8. Expiry Buckets, Triggers & Tier Routing `[SPEC §4, §5]`

### 8.1 Buckets

| Bucket | Target DTE | Setup trigger | Governing bias TFs |
|--------|-----------|---------------|--------------------|
| **0DTE** | 0 (same-day; enabled in v2.7 with cutoff rules) | 5m / 15m | 15m, 5m, 1D, 1H |
| **1-Day** | 1 (next session) | 15m (plus 5m early) | 1D, 15m, 5m, 1H |
| **1-Week** | 3–7 DTE (short swing) | 15m trigger on 1D/1W trend | 1W, 1D, 15m, 1H |
| **1-Month** | 20–35 DTE (swing/position) | 1D / 15m entry on 1M/1W trend | 1M, 1W, 1D, 15m, 1H |

Each candidate is routed across **all four buckets** and **all three tiers (ITM, ATM, OTM)**.

### 8.2 Trigger timing `[SPEC §4]`
- **Confirmed setups:** evaluate on **closed 15m bars** at `:00, :15, :30, :45`, **starting 09:45 NY**.
- **Early momentum entries:** evaluate on the **first closed 5m bar meeting its trigger**, using the **latest closed 15m bar** as the intraday bias anchor (carry-over bars make this available from the open).
- `1m` excluded.

### 8.3 Strike/tier rule for 0DTE & 1-Day `[SPEC §4, §6.3]`
No fixed ATM or ITM preference — **any** tier/strike meeting liquidity, spread, CTG, and strategy conditions is eligible, **unless OTM is temporarily paused** by the consecutive-stop circuit breaker (Section 12.3).

### 8.4 Entry-route rules `[SPEC §4.1]`

| Route | Evaluation | Binding rule |
|-------|-----------|--------------|
| **Early 5m entry** | First closed 5m bar meeting trigger; latest closed 15m bar as bias reference | Requires **aligned 15m AND 5m** bias. **Opposing 1D** → 0DTE & 1-Day = `WATCH (CONFLICT_1D_BIAS)`. **Neutral 1D** → entry allowed at the elevated regime score cutoff (see §13 / Q1) across any qualifying tier meeting strategy & CTG gates. |
| **Confirmed 15m entry** | Closed 15m bar (:00/:15/:30/:45) meeting confirmed trigger | **0DTE:** 5m alignment **mandatory** (`WATCH (CONFLICT_5M_BIAS)` if opposing). **1-Day / 1-Week / 1-Month:** 5m is **timing context only**, unless config `require_5m_on_15m_confirm: true`. |

`require_5m_on_15m_confirm` — config flag, default **`false`** `[SPEC §4: "unless require_5m_on_15m_confirm: true"]`.

### 8.5 1-Day E3 Reversal Exception `[SPEC §4.1]`
Applies **exclusively** to **Engine E3** reversal candidates in the **1-Day** bucket (not 0DTE, not other engines/buckets). It overrides an **opposing 1D bias** only if **ALL** hold:
1. E3 reversal trigger fires on a **confirmed 15m close** (or an **early 5m trigger with aligned 15m**);
2. **15m (EMA 20)** confirms the reversal direction;
3. Setup clears the **elevated reversal score floor ≥ 85**;
4. Contract passes **liquidity, spread, and CTG gates** (any qualifying tier);
5. Alert/log records `override_applied: "E3_1D_REVERSAL_EXCEPTION"`.

### 8.6 Two-group pre-alert conflict resolution `[SPEC §5]`
A conflict in one group isolates **only the affected bucket(s)** to `WATCH` with an explicit reason code; the other group is still evaluated.

**Step 1 — Classify direction.** `LONG` (bullish call / put-credit) or `SHORT` (bearish put / call-credit). Verify required closed bars exist (incl. multi-session warm-up). Missing → `WATCH (DATA_UNAVAILABLE)`.

**Step 2 — Group A (Same-Day/Intraday: 5m, 15m, 1D) → buckets 0DTE & 1-Day**
- If **15m** (and **5m** when entering on a 5m trigger, or on **any 0DTE** setup) matches candidate direction **and 1D is aligned (or NEUTRAL at elevated regime score cutoff)** → **Group A = PASS** (eligible for 0DTE & 1-Day).
- If **15m or required 5m opposes** → 0DTE & 1-Day = `WATCH (CONFLICT_INTRADAY_BIAS)`; **continue** to Group B.
- If **1D opposes** → 0DTE **and** 1-Day = `WATCH (CONFLICT_1D_BIAS)` **unconditionally**, except a qualifying **1-Day E3 reversal override** (§8.5).

**Step 3 — Group B (Weekly/Monthly: 1W, 1M)**
- **1-Week (1W + 1D):** governed strictly by 1W and 1D (**not** 1M). Both match → `PASS`; or 1W aligns while 1D NEUTRAL (elevated cutoff) → `PASS`. If 1W or 1D opposes → `WATCH (CONFLICT_HTF_BIAS)`.
- **1-Month (1M + 1W):** both match → `PASS`; or 1M NEUTRAL while 1W **and 1D** align → `PASS`. If 1M or 1W opposes or disagrees → `WATCH (CONFLICT_HTF_BIAS)`.
- Group B conflicts **never** suppress an aligned Group A alert (and 1-Week/1-Month conflicts never block 0DTE/1-Day).

**Step 4 — Attach 1H.** Compute 1H (EMA 20) bias; attach as `INFO_ONLY` to **all** emitted alerts and decision logs.

### 8.7 Routing decision procedure (implement as a pure function; no I/O)
```python
def route(candidate, bias):                    # bias: dict[TF] -> BiasSnapshot (closed bars, as-of eval time)
    d = candidate.direction                    # LONG -> BULLISH ; SHORT -> BEARISH
    A = lambda tf: bias[tf].state == aligned(d)
    O = lambda tf: bias[tf].state == opposite(d)
    N = lambda tf: bias[tf].state == Bias.NEUTRAL
    out = {}

    # ---- Group A: 0DTE & 1-Day ----
    need_5m_0dte = True
    need_5m_1day = candidate.trigger == EARLY_5M or cfg.require_5m_on_15m_confirm
    for bucket, need_5m in (("0DTE", need_5m_0dte), ("1-DAY", need_5m_1day)):
        reasons = []
        if data_missing(bucket): out[bucket] = WATCH("DATA_UNAVAILABLE"/FALLBACK_*) ; continue
        if not A("15m") or (need_5m and not A("5m")):          # opposing (and, see Q5, neutral)
            reasons.append("CONFLICT_INTRADAY_BIAS")           # 0DTE confirmed-15m w/ opposing 5m: "CONFLICT_5M_BIAS" (see Q4)
        if O("1D"):
            if not (bucket == "1-DAY" and e3_override_ok(candidate, bias)):
                reasons.append("CONFLICT_1D_BIAS")
            else:
                candidate.override_applied = "E3_1D_REVERSAL_EXCEPTION"
        score_floor = elevated_floor(candidate.regime) if N("1D") else base_floor(candidate.regime)
        out[bucket] = WATCH(reasons) if reasons else ALLOW(score_floor)

    # ---- Group B: independent of Group A ----
    out["1-WEEK"]  = ALLOW if (A("1W") and A("1D")) else \
                     ALLOW(elevated) if (A("1W") and N("1D")) else WATCH("CONFLICT_HTF_BIAS")
    out["1-MONTH"] = ALLOW if (A("1M") and A("1W")) else \
                     ALLOW if (N("1M") and A("1W") and A("1D")) else WATCH("CONFLICT_HTF_BIAS")
    return out   # + attach 1H as INFO_ONLY
```
`[ASSUMPTION – CONFIRM]` (closed-world reading): any case not explicitly listed as PASS in Group B (e.g., 1W NEUTRAL) → `WATCH (CONFLICT_HTF_BIAS)`. See Q5–Q7.

### 8.8 Per-bucket eligibility summary `[SPEC §4, §6.3 table]`

| Bucket | Tiers | Spread cap | Stops / exit | Notes |
|--------|-------|-----------|--------------|-------|
| 0DTE | ITM, ATM, OTM (no fixed preference) | **≤ 8%** | 30/40/50% tier stop **+ Early 0DTE stop + 15:45 NY EOD close** | Any strike meeting strategy rules, OI ≥ 250, spread ≤ 8%, CTG ≥ 1.50 sent unless OTM paused (N=3). 0DTE afternoon cutoff **14:30 NY**. |
| 1-Day | ITM, ATM, OTM (no fixed preference) | **≤ 15%** | 30/40/50% + 15:45 NY EOD close (≤7 DTE) | Includes qualifying E3 reversals. |
| 1-Week | ITM, ATM, OTM | **≤ 15%** | 30/40/50% + 15:45 NY EOD close (≤7 DTE) | Evaluated when 1W and 1D align. |
| 1-Month | ITM, ATM, OTM | **≤ 15%**; CTG ≥ 1.50 | 30/40/50%; **exempt from 15:45 EOD close while > 7 DTE** | Evaluated when 1M and 1W align; must clear CTG after spread & single-counted theta. |

---

## 9. Signal Engines `[SPEC §6.1]`

| Engine | Strategy | Status | Notes |
|--------|----------|--------|-------|
| **E1** | Trend / Momentum & Pullback | Active | Trend continuation + structured **pullback-to-EMA20** entries after confirmed bias shift (reduces late-breakout chasing/stop-outs). |
| **E2** | Breakout / Breakdown + Retest | Active | Opening-range / key-level breakouts with **volume confirmation** and **retest watchlist** tracking; primary volume generator; subject to v2.7 bias gating to cut invalidations. |
| **E3** | Exhaustion Reversal | Active | Mean-reversion at stretched intraday extremes; requires **explicit 15m/5m confirmation** and **tighter invalidation stops**; only engine eligible for the 1-Day E3 exception. |
| **E4** | Volatility Squeeze / Compression | **Active (Gated)** | Active on live server (per weekly telemetry); requires **strict v2.7 multi-timeframe bias alignment** and a **higher score cutoff** (value not given → `[ASSUMPTION – CONFIRM]`, config key `e4_extra_score_bump`, take from existing code/ask client). |
| **E5** | Options Flow Alignment | Active | Unusual sweep/block volume and net delta flow confirming directional underlying momentum. |
| **E6 / E7** | Events & Defined-Risk Spreads | Modular / Phased | E6: post-event drift filter isolating CPI/FOMC/earnings IV crush. E7: defined-risk credit/debit spreads for elevated IV Rank. Provide plug-in interfaces/stubs only; **not required to be activated** in v2.7 deliverable. |

Instruction: **do not rewrite existing engine trigger logic** found in the production repo. v2.7 changes are the bias gating layer, routing, scoring thresholds, and the refinements described above. If engine internals differ from the descriptions, report rather than silently change.

---

## 10. Hard Gates, Contract Selection & CTG `[SPEC §6.2, §6.3]`

### 10.1 Hard gates G01–G14
The PDF lists gate **categories** (not a numbered G01–G14 table), except **G09 = CTG**:
- Market-hours window, **including 0DTE afternoon cutoff at 14:30 NY**
- Allowlist (15 stocks + SPX/SPY/QQQ)
- Earnings / FOMC / CPI blackout
- Minimum option **open interest 250** contracts and **intraday volume 50** contracts
- Max **bid-ask spread %**: **8% (0DTE)**, **15% (1-Day, 1-Week, 1-Month)**
- **Delta bounds per tier** (ITM/ATM/OTM) — **values not in PDF** → take from existing production config
- Duplicate / cooldown suppression — **values not in PDF** → from existing config
- **G09 CTG**

`[ASSUMPTION – CONFIRM]` Map each category to its existing G-number in the production code; obtain/confirm the full G01–G14 table. Log **every gate's pass/fail** individually per candidate (array keyed by gate id).
"Separate testing of removing legacy 4H and VWAP filters is logged **prior to** composite scoring evaluation" — the ablation harness must log the 4H/VWAP-filter-removal results before composite scoring in the study output.

### 10.2 Contract-selection rules (starting parameters; deterministic) `[SPEC §6.3]`
1. **Liquidity & spread (baseline):** live non-stale quotes — `bid > 0`, `ask > bid`, `quote_age ≤ 5 sec`; **OI ≥ 250**; **volume ≥ 50** (15 equities + SPY, QQQ, SPX); relative spread `(ask − bid)/mid` **≤ 8% (0DTE)** / **≤ 15% (others)**. Spread caps tighten **only if** historical backtesting shows improved net results.
2. **No fixed strike preference** on 0DTE & 1-Day (see §8.3).
3. **Percentage-based risk (no dollar sizing):** tier premium stops **30% ITM / 40% ATM / 50% OTM**, plus underlying invalidation stops, plus **15:45 NY EOD exit for ≤7 DTE**. All outcomes/expectancy/drawdown in **% per trade**.
4. **CTG & execution pricing (G09):**
   - Entry at **live ask** (or conservative **mid + slippage**); target/stop exits at **bid**.
   - Black-Scholes repricing via `bs_reprice`; deduct remaining time to expiry **once** (single-counted theta — avoid double counting when repricing already shortens time to expiry).
   - Net of half-spread entry/exit slippage, commissions, theta over horizon **H**, and **adverse IV shock**.
   - **American-style early-exercise validation** on deep-ITM equity contracts.
   - Require starting **net G/L ≥ 1.50** and **breakeven underlying move `x_be ≤ 0.85 · EMH`**.
   - `G` = expected option gain at underlying **Target 1**; `L` = loss at the underlying **stop**.
   - Not specified (take from existing code or ask): H, IV-shock size, commission schedule, EMH definition. `[ASSUMPTION – CONFIRM]` early-exercise validation applies to American-style underlyings (equities, SPY, QQQ); SPX options are European-style/cash-settled.
   - Missing/wide quotes → fail liquidity gates **cleanly** (record reason, no crash).

---

## 11. Alert Lifecycle, Stops & Exits `[SPEC §6.2]`

### 11.1 Lifecycle
`SENT → ACTIVE → CLOSED`. Tracked outcomes: `T1_HIT`, `T2_HIT`, underlying `INVALIDATED`, `TIMEOUT`, tier `PREMIUM_STOP`, `EARLY_0DTE_UNDERLYING_STOP`, `EARLY_0DTE_BID_STOP`, and EOD close. Telegram lifecycle updates are required for at least `T1_HIT, T2_HIT, PREMIUM_STOP, TIMEOUT, INVALIDATED` `[SPEC §2]`; send/log the others too. TIMEOUT duration: not specified → existing code.

### 11.2 Tier percentage premium stops
**30% ITM · 40% ATM · 50% OTM** (percent of entry premium; **no fixed-dollar stops**). Alert shows e.g. `PREM_STOP=-40%`.

### 11.3 Mandatory End-of-Day Close
- **15:45 NY** — close **all active contracts with ≤ 7 DTE** (0DTE, 1-Day, 1-Week).
- `exit_reason: "EOD_CLOSE_1545_LE_7DTE"`.
- **1-Month** is exempt **while > 7 DTE**; once remaining DTE ≤ 7 the rule applies.
- Implementation notes: compute remaining DTE from expiry date `[ASSUMPTION – CONFIRM: calendar days]`; run the check each session at 15:45 for every ACTIVE signal.
- **Implication to confirm:** 1-Day and 1-Week contracts (≤7 DTE at entry) are always closed the same session at 15:45; only 1-Month positions can be held overnight.
- Early-close days (e.g., 13:00 close) are not addressed in the PDF `[ASSUMPTION – CONFIRM]` → config `eod_close_time`, with calendar-aware default; ask client.

### 11.4 Early 0DTE exit & slippage telemetry
Active 0DTE trades are monitored **continuously** (closed bars **and** live quotes) and exit **immediately, whichever comes first**, when:
- **(a)** underlying reaches/crosses its stop → `EARLY_0DTE_UNDERLYING_STOP`; or
- **(b)** a **current, valid** option bid (non-zero, non-crossed, within spread/staleness bounds) **reaches or falls below the contract loss threshold** → `EARLY_0DTE_BID_STOP`.
The **15m bar-close stop remains active as a secondary** exit route.
Each stop alert logs: `alert_trigger_price`, `subsequent_available_price`, `price_diff_pct`, `exit_latency_ms`, and canonical-ticker validation.
`[ASSUMPTION – CONFIRM]` "contract loss threshold" = `entry_price × (1 − tier_stop_pct)`. (Note: indicator/bias math stays closed-bar-only; this live-quote monitoring is an exit-risk mechanism.)

### 11.5 Breakeven-after-T1 `[SPEC §6.2, §7.1]`
**Excluded** from default production logic (1,046-trade Oct–Nov replay: ~−0.7 pp average return, ~−6 pp win rate). Implement as a **config-flagged ablation only** (default OFF), tested in isolation separately from baseline v2.7.

---

## 12. Circuit Breakers & Drawdown Guardrails `[SPEC §6.2]`

All thresholds are **starting values** — expose in config and make them ablation-sweepable.

### 12.1 Strategy drawdown: WARN MODE → WATCH
- Any strategy breaching **35.0% capital drawdown over 30 rolling trades** (bid exits; e.g., **Strategies 27, 37, 39**) automatically moves from passive **WARN MODE** to **WATCH** with reason **`DRAWDOWN_35PCT_30TRADES`**.
- In parallel, an **earlier test threshold of 25.0% over 20 rolling trades** is evaluated in **ablation logs** (not production routing).
- `[ASSUMPTION – CONFIRM]` Strategy IDs refer to existing production strategy IDs (locate in repo). Drawdown measured in cumulative **% return** terms (peak-to-trough of the rolling-window cumulative-return curve).

### 12.2 Bot-wide session loss limit
- Track cumulative realized/marked session return across **closed and active** signals, bot-wide.
- At **−150%** cumulative trade return → all **new** alert generation → `WATCH (CIRCUIT_BREAKER_SESSION_LOSS)` for the rest of the day; **continue managing open signals**.
- ⚠ Inconsistency: PDF says −150% is "equivalent to 3 full ATM/OTM stop-outs", but 3 × ATM(40%) = 120% and 3 × OTM(50%) = 150%. Implement **−150%** (explicit number), flag for confirmation.

### 12.3 Consecutive stop-out OTM suspension
- **N = 3** consecutive stop-outs → suspend OTM alerts (`OTM_SUSPENDED_CONSECUTIVE_STOPS`); ATM/ITM remain allowed.
- Resume (`OTM_RESUMED`) automatically after **M = 2** consecutive non-stopped / **T1+** closed trades, **or** at the next regular session open (**09:30 NY**).
- `[ASSUMPTION – CONFIRM]` counting scope (bot-wide vs per-symbol/bucket) and which exits count as "stop-outs" (`PREMIUM_STOP`, `EARLY_0DTE_*`, `INVALIDATED`?). Default: bot-wide; `PREMIUM_STOP` + `EARLY_0DTE_*_STOP` count.

---

## 13. Regime Scoring `[SPEC §6.2, §4]`

- Final score **0–100**; **renormalize active scoring axes**.
- Required: **≥ 80 in Trend/Expansion** regimes, **≥ 85 in Range/Event** regimes.
- Configurable **+5 score-bump ablation flag**.
- Neutral-1D entries (0DTE, 1-Day; 1-Week via 1W+neutral 1D) require the "elevated" cutoff: PDF text `(+5 pts / 80 Trend, 85 Range)`.
- 1-Day E3 exception floor: **≥ 85**.
- Track directional **PUT / CALL outcomes** (no directional quota is to be implemented).

> ⚠ **BLOCKER-LEVEL AMBIGUITY (Q1):** Section 4 says the elevated neutral-1D cutoff is "+5 pts / 80 Trend, 85 Range", while Section 6.2 says the standard requirement is already 80 / 85. Either (A) elevated = **80/85** literal (base is effectively 75/80 with a +5 v2.7 bump), or (B) elevated = base + 5 = **85/90**. **Do not guess silently.** Implement via config (`score.base_floor`, `score.neutral_1d_floor`, `score.plus5_ablation`) and use **literal PDF numbers 80/85** as the provisional default for all entries until the client confirms; run the backtest only after confirmation.

---

## 14. Alert Format & Audit Logging `[SPEC §7]`

### 14.1 Telegram alert template (reproduce structure exactly)
```
SIGNAL_ID: WSO-20261130-AAPL-004 | ENGINE: E1 | DIR: LONG | SCORE: 84 (TREND)
EXPIRY_BUCKET: 1-DAY (2026-12-01) | TIER: ATM | CONTRACT: AAPL 230C | BID/ASK: 2.42 / 2.46
BIAS_SNAPSHOT (CLOSED BARS, MULTI-SESSION WARM-UP):
1M (SMA10): BULLISH [C=229.80 > 218.40, dM=+1.15, bar=2026-10-31] -> PASS (GRP_B: 1M)
1W (EMA20): BULLISH [C=229.80 > 224.10, dM=+0.82, bar=2026-11-27] -> PASS (GRP_B: 1W/1M)
1D (EMA9/21): BULLISH [C=229.80 > 228.50 > 226.10, dM9=+0.44, bar=2026-11-27] -> ALLOW (GRP_A & 1W)
1H (EMA20): NEUTRAL [C=229.95, EMA20=229.90, dM=0.00, bar=10:00] -> INFO_ONLY
15m (EMA20): BULLISH [C=230.10 > 229.45, dM=+0.18, bar=10:15] -> ALLOW (GRP_A)
5m (EMA9/21): BULLISH [C=230.10 > 229.85 > 229.50, dM9=+0.09, bar=10:15] -> ALLOW (GRP_A)
ROUTE_DECISIONS: 0DTE=ALLOW | 1-DAY=ALLOW | 1-WEEK=ALLOW | 1-MONTH=ALLOW
LEVELS: ENTRY_ZONE=2.42-2.46 | UNDERLYING_STOP=228.90 | T1=231.40 | T2=232.80 | PREM_STOP=-40% | EOD_EXIT=15:45_NY
```
- `SIGNAL_ID` = `WSO-<YYYYMMDD>-<TICKER>-<NNN>` (3-digit per-day sequence `[ASSUMPTION – CONFIRM]` sequencing scope).
- Every TF line shows: state, closing price vs MA(s) (with the actual numbers), slope (`dM` / `dM9`), closed-bar timestamp, and the role/outcome (`PASS`/`ALLOW`/`INFO_ONLY`).
- When applicable add `override_applied: "E3_1D_REVERSAL_EXCEPTION"` and any `WATCH` reasons.
- **Use this sample as a golden test fixture**, including the 1H case: `C=229.95 > EMA20=229.90` yet `dM=0.00` → **NEUTRAL** (tie rule).
- The sample is illustrative (e.g., the same `C=229.80` is shown for 1M/1W/1D). Do not hard-code its values. Bar-timestamp convention (the sample's `bar=10:00` for 1H and `bar=10:15` for 15m/5m implies **bar close-time labels** and clock-hour-aligned hourly bars, i.e., 09:30–10:00 stub then 10:00–11:00…) `[ASSUMPTION – CONFIRM]`; follow the existing production convention if one exists.

### 14.2 Structured decision log (JSON lines + CSV export)
Write **one record per candidate × bucket × tier evaluation**, including WATCH/BLOCK ones. Minimum fields:
```jsonc
{
  "schema_version": "2.7",
  "ts_eval_ny": "...", "ts_eval_utc": "...",
  "signal_id": "...|null", "symbol": "AAPL", "ticker_validated": true,
  "engine": "E1", "direction": "LONG", "trigger": "EARLY_5M|CONFIRMED_15M",
  "regime": "TREND|RANGE|EVENT|EXPANSION", "score": 84, "score_floor_applied": 80, "score_bump_applied": 0,
  "bias_snapshot": { "1M": {"indicator":"SMA10","state":"BULLISH","close":0,"ma_t1":0,"ma_t2":0,"slope":0,
                            "ema21":null,"bar_close_ts":"...","bars_available":0,"fallback_code":null,"role":"PASS"},
                     "1W": {}, "1D": {}, "1H": {}, "15m": {}, "5m": {} },
  "groups": {"A":"PASS|WATCH","B_1W":"PASS|WATCH","B_1M":"PASS|WATCH"},
  "route_decisions": {"0DTE":"ALLOW|WATCH|BLOCK","1-DAY":"...","1-WEEK":"...","1-MONTH":"..."},
  "reason_codes": ["CONFLICT_1D_BIAS"], "override_applied": null,
  "bucket": "1-DAY", "tier": "ATM", "contract": "AAPL 230C", "bid": 2.42, "ask": 2.46, "quote_age_s": 0.4,
  "gates": {"G01":{"pass":true,"detail":""}, "...": {}, "G09":{"pass":true,"ctg":1.8,"x_be":0,"emh":0}},
  "circuit_breakers": {"session_cum_return_pct":0,"consec_stops":0,"otm_suspended":false,"strategy_dd_state":"WARN|WATCH"},
  "outcome": "ALLOW|BLOCK|INFO_ONLY",
  "lifecycle": {"state":"SENT|ACTIVE|CLOSED","exit_reason":null,"return_pct":null,
                "alert_trigger_price":null,"subsequent_available_price":null,"price_diff_pct":null,"exit_latency_ms":null}
}
```
Logging rules: append-only, never drop a candidate; WATCH reason always present; 1H always present as `INFO_ONLY`; all timestamps are **closed-bar** timestamps; versioned schema.

### 14.3 Conformance auditor (recommended tool)
Build a script that **re-derives** every logged bias state, route decision, and gate result from the logged inputs and flags any mismatch — this is how "100% alignment with Sections 3–7" is demonstrated.

---

## 15. Historical Backtest & Acceptance Gate `[SPEC §7.1 Step 2]`

### 15.1 Required comparisons
- **Baseline: "without v2.7 bias"** vs. **"with v2.7 bias"**.
- **Isolated removal tests of legacy 4H and VWAP filters** (each separately).
- Measured by **signal count** and **% profitability per trade** across **every expiry bucket** (0DTE, 1-Day, 1-Week, 1-Month) **and** **every tier** (ITM, ATM, OTM).
- Post-T1 breakeven stop tested **in isolation**, separately from baseline v2.7.

### 15.2 Binding acceptance criterion
> The v2.7 bias rules must **increase both the number of signals and the percentage profitability per trade for each individual expiry bucket**. If **any** expiry bucket fails to improve on **both** metrics, the rules must be **adjusted and re-verified before going live**.

- `[ASSUMPTION – CONFIRM]` "% profitability per trade" = mean % return per trade (expectancy). Also report win rate, median, drawdown, T1/T2/stop mix for context.
- Report buckets and tiers in a matrix (bucket × tier) with counts, mean % return, win rate, drawdown, and Before/After deltas; explicit PASS/FAIL per bucket.
- If a bucket fails: iterate on bias rules/params (within spec-permitted tunables), document each iteration, re-run. Do not weaken the criterion or cherry-pick periods.
- Note the inherent tension (bias gating can reduce signal count while the criterion demands more signals); handle via honest reporting and, if needed, escalate to the client rather than altering definitions.

### 15.3 Ablation / sweep hooks (all default to PDF starting values)
- v2.7 bias ON/OFF; 4H filter ON/OFF; VWAP filter ON/OFF (legacy, backtest-only)
- `require_5m_on_15m_confirm` true/false
- +5 score-bump flag
- Breakeven-after-T1 ON/OFF
- Drawdown breaker: **35%/30 trades** (production) vs **25%/20 trades** (ablation)
- Session loss limit **−150%**; OTM suspension **N=3, M=2**
- Spread caps **8% / 15%** (tighten only if backtest proves net improvement)
- OI **250**, volume **50**, CTG **1.50**, `x_be ≤ 0.85·EMH`

### 15.4 Backtest integrity requirements
- Same code path for bias, routing, gates, CTG as production (no re-implementation).
- Strict as-of data (Section 6.2), multi-session warm-up, 15m confirmed evaluations from 09:45, early 5m logic, 14:30 0DTE cutoff, 15:45 EOD close, early-0DTE exits (approximate with available quote data and state the limitation), premium stops, percentage returns.
- Use historical NBBO/option data (ThetaData history) where available; document data coverage/limits. Net returns must include half-spread, commissions, slippage.
- Deterministic and reproducible: fixed config hash, data version, and seed recorded in every report.
- Output: reports (CSV/JSON + a readable summary) + the full decision logs.

---

## 16. Deployment & 1-Week Verification `[SPEC §7.1 Steps 1 & 3]`

1. **Only after** the acceptance gate passes: deploy the approved v2.7 codebase to the **client's production server** (update in place; version-tag; keep rollback path; legacy 4H/VWAP not active).
2. Run in **signal-only mode** for **at least 7 calendar days (5 full US trading sessions)**; ensure the run contains 5 *full* sessions (early-close sessions need care).
3. Deliver: all Telegram alerts, complete structured decision logs, lifecycle outcomes (including **15:45 NY EOD exits for ≤7 DTE**).
4. Confirm **100% alignment** with PDF Sections 3 through 7 via the conformance auditor (§14.3); provide a verification report listing any deviation.
5. Verify before go-live: no order placement possible; ThetaData terminal reachable at `127.0.0.1:25503`; IB connection healthy; Telegram delivery; calendar/events data current.

---

## 17. Proposed Configuration (all spec values; mark unknowns `null` — do not invent)

```yaml
spec_version: "2.7"
execution_mode: SIGNAL_ONLY
order_routing: BLOCKED
timezone: America/New_York
session: {open: "09:30", close: "16:00", first_confirmed_15m_eval: "09:45", eod_close_time: "15:45", eod_close_max_dte: 7,
          zero_dte_cutoff: "14:30"}
universe:
  equities: [NVDA, AAPL, MSFT, GOOGL, AMD, AVGO, MU, CRM, CRWD, META, MSTR, PLTR, AMZN, INTC, TSLA]
  indices_etfs: [SPX, SPY, QQQ]
  context_only: [VIX]
  excluded: [NDX, NOW, MRVL, SNDK, IBM, LLY, QCOM, ORCL]
  strict_guardrail_symbols: {MSTR: null, AMZN: null, INTC: null, TSLA: null}   # values: ASK CLIENT
bias:
  timeframes: {1M: {ind: SMA10, min_bars: 11}, 1W: {ind: EMA20, min_bars: 21}, 1D: {ind: EMA9_21, min_bars: 22},
               1H: {ind: EMA20, min_bars: 21, info_only: true}, 15m: {ind: EMA20, min_bars: 21}, 5m: {ind: EMA9_21, min_bars: 22}}
  epsilon: 0                       # MUST remain 0
  legacy_4h_filter: false          # ablation only
  legacy_vwap_filter: false        # ablation only
  require_5m_on_15m_confirm: false
score:
  base_floor: {trend_expansion: 80, range_event: 85}
  neutral_1d_floor: {trend_expansion: 80, range_event: 85}   # Q1 - CONFIRM (alt: 85/90)
  plus5_ablation: false
  e3_1d_reversal_floor: 85
  e4_extra_score_bump: null        # ASK CLIENT
gates:
  min_open_interest: 250
  min_volume: 50
  quote_max_age_s: 5
  max_spread_pct: {0DTE: 8, 1-DAY: 15, 1-WEEK: 15, 1-MONTH: 15}
  delta_bounds: {ITM: null, ATM: null, OTM: null}   # from existing production config
  cooldown: null                                     # from existing production config
ctg: {min_reward_risk: 1.50, max_xbe_over_emh: 0.85, horizon_H: null, iv_shock: null, commissions: null}
risk:
  premium_stop_pct: {ITM: 30, ATM: 40, OTM: 50}
  breakeven_after_t1: false
  drawdown_breaker: {rolling_trades: 30, drawdown_pct: 35, ablation: {rolling_trades: 20, drawdown_pct: 25}}
  session_loss_limit_pct: -150
  otm_suspension: {N_consecutive_stops: 3, M_resume_trades: 2, resume_at_open: "09:30"}
dte_buckets: {0DTE: [0, 0], 1-DAY: "next_session", 1-WEEK: [3, 7], 1-MONTH: [20, 35]}
```

---

## 18. Enum / Reason-Code Registry (use exact strings)

- **Bias:** `BULLISH, BEARISH, NEUTRAL`
- **Route outcomes:** `ALLOW, WATCH, BLOCK, INFO_ONLY, PASS`
- **WATCH / fallback codes:** `DATA_UNAVAILABLE, FALLBACK_INSUFFICIENT_HISTORY, FALLBACK_MISSING_15M, FALLBACK_MISSING_5M, CONFLICT_1D_BIAS, CONFLICT_5M_BIAS, CONFLICT_INTRADAY_BIAS, CONFLICT_HTF_BIAS`
- **Breaker codes:** `DRAWDOWN_35PCT_30TRADES, CIRCUIT_BREAKER_SESSION_LOSS, OTM_SUSPENDED_CONSECUTIVE_STOPS, OTM_RESUMED`
- **Lifecycle:** `SENT, ACTIVE, CLOSED`
- **Exit/outcome:** `T1_HIT, T2_HIT, PREMIUM_STOP, TIMEOUT, INVALIDATED, EARLY_0DTE_UNDERLYING_STOP, EARLY_0DTE_BID_STOP`, exit_reason `EOD_CLOSE_1545_LE_7DTE`
- **Override tag:** `override_applied: "E3_1D_REVERSAL_EXCEPTION"`
- **Directions:** `LONG` (bullish call / put-credit), `SHORT` (bearish put / call-credit)
- **Regimes:** Trend/Expansion, Range/Event
- **Engines:** `E1…E7`
- **Config flag:** `require_5m_on_15m_confirm`
- **Telemetry fields:** `alert_trigger_price, subsequent_available_price, price_diff_pct, exit_latency_ms`

---

## 19. Test Requirements (minimum)

1. **Bias unit tests** per TF: bullish/bearish/neutral, exact tie (`ΔM = 0`), mixed side/slope, boundary equality (`C == MA`), insufficient-history fallbacks (10/11 monthly, 20/21 weekly, 21/22 daily, etc.).
2. **No look-ahead:** truncating future data never changes bias at time `T`; daily/weekly/monthly use previous completed bars only.
3. **Warm-up:** at 09:30/09:35/09:45 bias is available from carried-over bars; fails only when history truly missing.
4. **Routing matrix:** exhaustive truth-table tests over {BULL, BEAR, NEUTRAL}^(1M,1W,1D,15m,5m) × {LONG, SHORT} × trigger type × `require_5m_on_15m_confirm` × bucket; verify Group B never suppresses Group A and vice-versa; 1-Week never needs 1M; 1H never gates.
5. **E3 exception:** all 5 conditions individually toggled; engine ≠ E3 / bucket ≠ 1-Day never overridden; log tag present.
6. **Gates:** OI/vol/spread/quote-age boundaries (249/250, 49/50, 8%/15% edges, `bid=0`, crossed quotes, stale quote 5s).
7. **CTG:** G/L = 1.50 and `x_be = 0.85·EMH` boundaries; theta counted exactly once; entry at ask, exit at bid.
8. **Breakers:** −150% session loss; N=3 → OTM suspended (ATM/ITM unaffected); M=2 or 09:30 reset; 35%/30 and 25%/20 drawdown logic.
9. **Exits:** 15:45 EOD for ≤7 DTE (0DTE/1-Day/1-Week), 1-Month exempt >7 DTE; early-0DTE underlying/bid stop (first-to-fire), invalid bid ignored; premium stop percentages 30/40/50.
10. **Ticker validation:** `QQQ` accepted, `OOO` rejected; removed/excluded tickers rejected; `VIX` never alerted.
11. **Signal-only safety:** no code path can place an order.
12. **Alert/log format:** golden test from the §14.1 sample; every record has bias values, slopes, closed-bar timestamps, outcome.
13. **Backtest vs live parity:** same inputs → identical decisions.

---

## 20. Spec Gaps, Ambiguities & Inconsistencies (raise with client; defaults are provisional)

| # | Issue | Provisional default |
|---|-------|--------------------|
| **Q1** | Elevated neutral-1D cutoff `(+5 pts / 80 Trend, 85 Range)` vs base 80/85 in §6.2 (see §13) | Literal 80/85, config-driven; **confirm before backtest** |
| Q2 | G01–G14 numbered table not provided (only categories; G09 = CTG) | Map to existing production gate IDs |
| Q3 | Delta bounds per tier, duplicate/cooldown, blackout windows, TIMEOUT duration, EMH, H, IV shock, commissions, E4 higher cutoff, strict MSTR/AMZN/INTC/TSLA guardrails: values absent | Read from existing config; else ask. Never invent |
| Q4 | Reason code for opposing 5m: §4.1 says `CONFLICT_5M_BIAS` (0DTE confirmed 15m), §5 says `CONFLICT_INTRADAY_BIAS` | Use `CONFLICT_5M_BIAS` when specifically 5m fails on a 0DTE confirmed-15m entry; `CONFLICT_INTRADAY_BIAS` otherwise. Log all applicable codes |
| Q5 | NEUTRAL 15m/5m where "mandatory alignment" is required (spec only describes *opposing*) | Treat as not aligned → WATCH with `CONFLICT_INTRADAY_BIAS` + detail `neutral` |
| Q6 | 1-Week/1-Month with NEUTRAL 1W (or 1M neutral without 1W+1D aligned) not specified | Closed-world: anything not explicitly PASS → `WATCH (CONFLICT_HTF_BIAS)` |
| Q7 | Is 15m bias mandatory for 1-Week/1-Month ("15m: ALLOW entry timing")? | Not a blocking gate; logged |
| Q8 | "BLOCK counter-trend" (§4 table) vs "WATCH" (§5) wording | No alert; record `route=WATCH` + reason; outcome logged as BLOCK for gating failures |
| Q9 | Multiple simultaneous conflict codes: precedence | Record all; primary = `DATA_UNAVAILABLE` > `FALLBACK_*` > `CONFLICT_INTRADAY/5M` > `CONFLICT_1D_BIAS` > `CONFLICT_HTF_BIAS` |
| Q10 | 1-Day "next session" (Friday → Monday = 3 calendar days) overlaps 1-Week 3–7 DTE | Bucket precedence 0DTE → 1-Day → 1-Week → 1-Month; confirm |
| Q11 | Session-loss "−150% = 3 full ATM/OTM stop-outs" arithmetic mismatch (ATM 40%) | Implement −150% |
| Q12 | 0DTE cutoff 14:30 inclusive/exclusive | Last eligible evaluation = bar closing at 14:30:00; later blocked |
| Q13 | Last new-entry time for ≤7 DTE vs 15:45 EOD close; early-close sessions | No new ≤7 DTE entries at/after 15:45; calendar-aware config; confirm |
| Q14 | ≤7 DTE contracts always closed same day (1-Day, 1-Week day-trades only) | Implement as written; confirm intended |
| Q15 | Consecutive-stop scope & which exits count as stop-outs; strategy IDs 27/37/39; drawdown definition | Bot-wide; premium & early-0DTE stops; cumulative-% peak-to-trough |
| Q16 | Hourly-bar alignment & timestamp convention (sample implies close-time labels) | Follow existing production convention |
| Q17 | EMA seeding/warm-up length; split/dividend adjustment | Keep production behavior; document |
| Q18 | Definition of "% profitability per trade" for acceptance | Mean % return per trade (+ report others) |
| Q19 | `L` in CTG = loss at underlying stop vs premium stop cap | As written (underlying stop); config option to cap |
| Q20 | Approval signature block blank | **No deliverable code until written approval** |

---

## 21. Recommended Implementation Plan

**Phase 0 – Gate:** verify written approval (§1.1). Without it → stop after Phase 1 (read-only).
**Phase 1 – Discovery (read-only):** inspect the existing repo/config: engines E1–E5 (and any E6/E7 stubs), gates (G01–G14), strategy IDs (27, 37, 39…), scoring, lifecycle, logging, Telegram, IB/Theta adapters, events.csv, deploy scripts. Produce a gap analysis against this file and finalize the Q-list.
**Phase 2 – Foundations:** single as-of closed-bar accessor; bar construction (5m→15m/1H/1D/1W/1M); multi-session warm-up/backfill; canonical ticker validator; signal-only safety lock + tests.
**Phase 3 – Bias engine:** classifiers, snapshots, fallbacks, tie rule; unit + look-ahead tests.
**Phase 4 – Routing:** buckets, Group A/B, E3 exception, reason codes, elevated cutoff; truth-table tests.
**Phase 5 – Gates/CTG/risk:** contract selection, spreads, OI/vol, CTG, premium stops, 15:45 EOD, early-0DTE exits + telemetry, circuit breakers, drawdown logic; remove legacy 4H/VWAP from active path (keep ablation-only flags).
**Phase 6 – Output:** alert template, JSON/CSV logs, lifecycle updates, conformance auditor.
**Phase 7 – Backtest & ablations:** run per §15, produce acceptance report; iterate if any bucket fails.
**Phase 8 – Deploy & verify:** per §16; deliver logs and verification report.

### Definition of Done checklist
- [ ] Written approval recorded
- [ ] All non-negotiable mandates (§1.2) enforced and tested
- [ ] Bias engine matches §7 exactly (incl. tie rule, fallbacks, closed-bar-only)
- [ ] Routing matches §8 (Group A/B independence, E3 exception, 1H INFO_ONLY, 1-Week excludes 1M)
- [ ] Universe/ticker validation correct (15 + 3, VIX context, NDX excluded)
- [ ] Gates, CTG, premium stops, EOD close, early-0DTE exits, breakers implemented with spec starting values
- [ ] Alert format & logs include bias states, MA values, slopes, closed-bar timestamps, outcomes
- [ ] Backtest report: before/after + 4H/VWAP removal + breakeven-after-T1 ablation; every bucket improves on **both** metrics
- [ ] Deployed on client server; 7 calendar days / 5 full sessions signal-only run completed
- [ ] Conformance auditor shows 100% alignment with PDF Sections 3–7
- [ ] All open questions (§20) answered or explicitly accepted by the client

---

## 22. Traceability (PDF section → this file)

| PDF section | Topic | This file |
|-------------|-------|-----------|
| 1 | Governance, precedence, scope, mandates | §1, §2, §3 |
| 2 | Architecture, data feeds, universe | §4, §5 |
| 3 | Multi-timeframe bias rules, warm-up, ties | §6, §7 |
| 4 / 4.1 | Expiry buckets, triggers, early vs confirmed, E3 exception | §8 |
| 5 | Two-group pre-alert conflict resolution | §8.6–8.7 |
| 6.1 | Signal engines | §9 |
| 6.2 | Hard gates, CTG, early 0DTE exit, breakers, scoring, lifecycle, EOD | §10–§13 |
| 6.3 | Contract selection framework + per-bucket table | §8.8, §10.2 |
| 7 | Alert format & audit logging | §14 |
| 7.1 | Acceptance rule, backtest, deployment, 1-week verification | §15, §16 |