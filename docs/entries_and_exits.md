# How the bot enters and exits (delivered version, 24 October 2026)

Files: `bot/signals/pipeline.py` (decide and send), `bot/signals/risk.py` (levels and prices),
`bot/signals/state.py` (trigger and exits), `bot/signals/recorder.py` (how results are counted), `bot/config/bot.cfg`.
The bot runs one cycle every minute, about 8 seconds after each 1-minute bar closes, during the regular session only.

---

## 0. The whole thing in 10 lines

1. A filter finds a **setup with a price level** (breakout or breakdown level) on the daily, 1H or 15m chart.
2. The direction gate says CALL or PUT (the 4H not strongly against + at least 1 confirmation).
3. **Confirmation:** the last completed **5m bar** of today closed beyond that level (buffer 0).
4. A contract is chosen and scored; **score >= 80 + every gate passes** -> the alert is **sent** (state SENT).
5. The alert shows: contract, expiry, **Entry (the ask)**, Target 1, Target 2, Stop (contract prices), the technical
   stop on the stock, score.
6. **Trigger (after sending):** a 5m bar that ends after the alert closes beyond the level **and** price is on the
   right side of VWAP, inside the validity window -> **ACTIVE** + "triggered" reply. Otherwise the alert closes
   (EXPIRED).
7. **Targets:** checked every minute on the contract **mid**. T1 = message only. T2 = close (win).
8. **Stop:** checked when a **15m bar closes** (5m for 0DTE): contract mid at or below the contract stop -> close.
9. **Time stop:** T1 not reached within N 15m bars after the trigger -> close at the current mid.
10. **Result** in the reports = (exit mid - entry ask) x 100, one contract. No end-of-day close, trades carry overnight.

---

## 1. Entry, step by step

### 1.1 Setup and level
- Filters (1-31, 35-39, PUT mirrors 41-47, fallbacks) produce detections; the engines merge them into one setup per
  direction with a **level** (`setup.level`) and sometimes a **stop reference** (`setup.stop_ref`, e.g. a pattern low).
- The level comes from completed bars only. It can come from older bars (a daily resistance from days ago), see 7.1.
- Direction gate (`analysis/direction.py`): the 4H must not be against the setup (with the trend fallback only a strong
  opposition blocks) and at least 1 confirmation must pass (momentum, volume or VWAP; otherwise options flow).

### 1.2 Confirmation (before anything is sent) - `pipeline._confirmed`
- The **last completed 5m bar** (`[trigger] confirm_tf = 5m`) must be from today and close **above the level**
  (CALL) or **below** (PUT). `confirm_buffer_atr = 0.0`, so 1 cent beyond counts.
- It is checked every minute. As long as the last 5m close is beyond the level, the setup stays confirmed.

### 1.3 Send conditions (all must hold) - `pipeline._evaluate`
| Check | Rule |
|---|---|
| Score | >= 80 (`[grades] send_min`). 75-79 = WATCH, internal only (`send_watch_alerts = false`) |
| Gates | fresh stock price (<= 15 s), clear direction, event risk (earnings, CPI/FOMC), measurable stop, dedup, flow if it is the only confirmation |
| Contract gates | DTE/delta band, OI >= 500, volume curve, spread <= 15% (0DTE <= 8%), theta limit. IV Rank only costs points, never blocks |
| Kill switch | off |
| Time window | from 09:30 (`first_alert_min_after_open = 0`) until 15 min before the close (15:45 stocks, 16:00 SPX/SPY/QQQ). No new 0DTE after 15:00 |
| Caps | max 3 open per sector and direction, max 12 open risks per direction (indexes = one risk) |
| Dedup | never two open signals on the **same contract**. Same symbol + direction + engine within 30 min is blocked unless the score is 5+ higher or the level moved > 0.2%. After 30 minutes the same setup can be sent again |
| Final quote check | a fresh quote of the contract: age <= 60 s and spread <= 15% (all types), else dropped |
| Sanity drop | dropped if the stock is already at or past Target 1, or the contract T1 <= entry, or the contract stop >= entry |

- Band order: same-day first, then 1-7, 8-30, 31-90 days. If the chosen contract cannot be sent, the next band's
  contract is tried.

### 1.4 What the subscriber sees (`config/templates/alert_caption.txt`)
Card image + one caption: contract and strike, expiry (0DTE tag), **Entry $**, **Target 1 $**, **Target 2 $**,
**Stop $** (all contract prices), "technical stop: 15m close below/above $X" (the stock level), score, disclaimer.
The caption does not show the trigger level or the validity minutes.

### 1.5 Trigger after sending (SENT -> ACTIVE) - `state._advance`
Every minute, for each SENT alert:
- **Triggered** if the last completed 5m bar **ends after the alert time**, closes beyond the trigger level (= the
  setup level, buffer 0), the stock's last 1m close is on the right side of the **session VWAP** (SPX uses SPY), and
  that bar ended inside the validity window. -> state ACTIVE, reply "🚀 triggered" with the stock and contract price.
- Else, if a stop bar (15m, 5m for 0DTE) that started after the alert **closed beyond the stock invalidation** ->
  CLOSED `INVALIDATED_BEFORE_TRIGGER`, reply "invalidated". Not counted as a trade.
- Else, if the validity ran out -> CLOSED `EXPIRED`, reply "not triggered within N minutes, alert expired". Not
  counted as a trade.

| Type | DTE | Delta | Validity (wait for trigger) | Stop bar | Time stop (15m bars) |
|---|---|---|---|---|---|
| 0DTE | 0 | 0.55-0.75 | 15 min | 5m | 4 = 1 hour |
| Short | 1-7 | 0.45-0.65 | 25 min | 15m | 8 = 2 hours |
| Swing | 8-30 | 0.50-0.70 | 60 min | 15m | 26 = 1 session |
| Position | 31-90 | 0.60-0.80 | 120 min | 15m | 78 = 3 sessions |

**In practice** (169 posted alerts Oct 15-20): 154 triggered (91%), 132 of them within 6 minutes. Because the alert
already needs a 5m close beyond the level, the trigger is usually the **next** 5m close. 13 expired, 2 were
invalidated before the trigger.

---

## 2. The numbers in the alert - `risk.plan` and `risk.contract_levels`

### 2.1 Stock levels (stop, R, targets)
- **ATR** = ATR of 15m bars (0DTE: ATR of 5m bars, Bader Oct 19). Fallbacks: 0.5 x ATR1H, then 0.25 x daily ATR.
- **Stock entry** = the trigger level, or the live price if price is already beyond it (CALL: max, PUT: min).
- **Stop candidates (CALL, mirror for PUT):**
  - setup level (or its stop reference, whichever is lower) - 0.5 ATR
  - low of the last completed 15m bar (5m for 0DTE) - 0.5 ATR
  - take the **highest one below the entry** (the tighter). None below -> entry - 1 ATR.
- **Distance clamp:** stop distance kept between **1 ATR and 3 ATR** from the entry (Bader Oct 15).
- **R** = entry - stop. **T1 = entry + 1R. T2 = entry + 2R**, replaced by the nearest daily resistance between T1 and
  T2 if one exists (`use_next_level_for_t2 = true`).

### 2.2 Contract prices shown (Bader, call 9: stop and targets on the contract)
- Each stock level is turned into a contract price with **Black-Scholes**, anchored to the live mid:
  `contract level = live mid + BS(stock at that level) - BS(stock now)`, with the contract's own IV, rate 4%, time to
  16:00 on expiry day (minimum 30 min). No IV -> delta only.
- **Entry shown** = the contract **ask** (if the stock has slipped back before the level: the BS price at the
  trigger level + half the spread).
- **Entry max** (stored, not in the caption) = entry x 1.03 rounded up to $0.05.
- For longer contracts the contract stop and targets are small percentages (delta ~0.5 x a 1-3 ATR15 stock move),
  e.g. AVGO swing: stop -8%, T1 +7%, T2 +14% (section 6). Request R2 (section 8) asks for fixed percentages instead.

---

## 3. Exit, step by step (ACTIVE) - `state._contract_exits`

Every minute the bot pulls a fresh ThetaData quote of the contract and computes the **mid** = (bid + ask) / 2.

| Exit | When it is checked | Price used | Rule | Outcome code | Message |
|---|---|---|---|---|---|
| Target 1 | every minute | contract mid | mid >= T1 | stays ACTIVE (t1 stamped) | 🎯 target 1 reached |
| Target 2 | every minute | contract mid | mid >= T2 | `TARGET` | 🏁 target 2, signal closed |
| Stop | once per **15m bar close** (5m for 0DTE), read within 150 s after the close | contract mid at that moment | mid <= contract stop | `INVALIDATED`, or `INVALIDATED_AFTER_T1` | 🛡 stop hit |
| Time stop | every minute | contract mid now | T1 not reached within N completed 15m bars after the trigger | `TIMEOUT` | ⏱ time stop |
| Expiry | 16:00:30 pass on expiry day | last mid | contract expired | `EXPIRY` or `T1_THEN_EXPIRY` | none |

- Order inside one minute: T1, T2, stop, then time stop, then expiry.
- **After T1** the stop stays at the original contract stop and the time stop no longer applies.
- **First stop check after the trigger** is at the close of the first stop bar that starts after the trigger minute
  (up to 30 minutes later with 15m bars).
- **Overnight / weekend:** no end-of-day close. The stop is next checked at the first 15m close of the next session
  (09:45), the targets from 09:31. The time stop counts bars across sessions (history is loaded).
- **End of session:** at 16:00:30 the bot completes the last bar and runs one final pass (stop on the closing bar,
  expiry closes). Tracking stops at 16:00 (SPXW options trade to 16:15).
- Before the trigger the stop is the **stock** close beyond the invalidation; after the trigger it is the **contract
  mid** at the bar close. Close to each other through Black-Scholes, not identical (IV and time decay move the
  contract on their own).

---

## 4. All follow-up messages (replies to the alert)

| Message | Sent when |
|---|---|
| 🚀 triggered | SENT -> ACTIVE |
| ⌛ expired | not triggered within the validity |
| 🛡 invalidated (stock) | stock stop bar closed beyond the invalidation before the trigger |
| 🎯 target 1 | contract mid >= T1 |
| 🏁 target 2 | contract mid >= T2, closed |
| 🛡 stop hit | contract mid <= stop at a stop-bar close, closed |
| ⏱ time stop | T1 not reached in N 15m bars, closed |
| (none) | contract expiry close |

The % in the replies = mid now vs the **mid at the alert**. The reports use the **entry (ask)**.

---

## 5. How results are counted (daily/weekly report images)

- A **trade** = a posted entry alert that **triggered**. EXPIRED and INVALIDATED_BEFORE_TRIGGER are not trades.
- Result = (last contract mid - entry ask) x 100 for one contract. > $0 = win, anything else = loss.
- Counted on the day it **closed**; trades still open are listed with their latest mid and not counted.
- Entry at the ask, exit at the mid.
- Oct 15-20, 169 posted: 27 T2, 18 stopped after T1, 44 stopped, 52 time stop, 1 T1 then expiry, 13 expired,
  2 invalidated before trigger, 12 still open on Oct 20. T1 was reached by 50.

---

## 6. Two real trades (server data, Oct 19-20)

**AVGO PUT, swing (8-30 days), sent Oct 19 15:05 -> win**
- Setup level 365.73 (daily), stock at 335.42 (8% below the level); one of 9 PUT alerts on this level that day.
- Stock: entry 335.42, stop 336.81 (R 1.39), T1 334.03, T2 332.63.
- Contract: mid 10.00, **entry 10.10** (ask), entry max 10.45, **stop 9.32 (-8%)**, **T1 10.76 (+7%)**, **T2 11.53 (+14%)**.
- Triggered 15:10 (the next 5m close). Overnight gap down: T1 and T2 both at 09:31 Oct 20, closed at mid 11.575
  -> **+$148**.

**AMZN CALL, swing, sent Oct 19 15:24 -> loss**
- Setup level 258.22 (1H), stock at 263.35 (2% above the level).
- Stock: entry 263.35, stop 261.74 (R 1.61), T1 264.96, T2 266.58.
- Contract: **entry 7.29**, **stop 6.24 (-14%)**, **T1 8.23 (+13%)**, **T2 9.34 (+28%)**.
- Triggered 15:25. Held overnight. Oct 20 the first 15m bar (09:30-09:45) closed with mid 5.40 <= 6.24 -> closed at
  **5.40, -$189** (-26%: the stop is evaluated at the 15m close, which came after the overnight gap).

---

## 7. Behaviour notes

1. **Levels from older bars.** Confirmation and trigger compare the 5m close with the setup level only. When price is
   already well beyond an older level (AVGO 8%), both are met at once, and the same setup can be sent again after the
   30-minute dedup window (request C5 in section 8 limits this to one alert per setup per day).
2. **Stop on the bar close.** The stop is evaluated at the stop-bar close, so a gap or a fast move can close a trade
   beyond its stop price (AMZN -26% vs -14%). Touch vs 5m close for fixed percentages is an open question (section 8).
3. **Stop read window.** The stop reads the contract mid within 150 s after the bar close; when no quote is available
   in that window (or the bid is 0), the next bar close is used.
4. **Targets** are checked once a minute on the mid.
5. **0DTE**: the stop uses 5m bars, the time stop counts 15m bars (4 = 1 hour); no reply at the 16:00 expiry close.
6. **No end-of-day close**: short-term contracts can be held overnight and over the weekend (request C1).
7. **First alert time**: from 09:30 (`first_alert_min_after_open = 0`); request C6 asks for 09:45.
8. **Entry and trigger**: the alert shows the entry price, and the bot counts the trade from the trigger (1.5);
   request R1 makes the alert itself the entry.

---

## 8. Requested changes, not in the delivered version

Requested by Bader on the Oct 20 call (R1-R4) or proposed with measurements on Oct 21 (C1-C6); Bader's decision is
pending. Details: Oct 20 call notes and the Oct 21 messages.

| Item | Change in the code |
|---|---|
| R1 market entry at once | alert = ACTIVE at send, entry = ask at send; no SENT stage, no trigger, no "triggered"/"expired" messages |
| R2 fixed % | contract stop = entry x 0.75, T1 x 1.25, T2 x 1.50, new T3 x 1.75 (replaces the Black-Scholes levels) |
| R3 stop to entry after T1 | after T1 the stop becomes the entry; the T1 message shows the new stop and the next targets |
| R4 messages only for targets and stop | drop the triggered / expired / time-stop / invalidated replies |
| Open question | stop on touch (any minute's mid) or on a 5m close |
| Open question | time stop kept or dropped with fixed percentages |
| C1 | close 0DTE and 1-7 day contracts at 15:55 New York |
| C2 | 0DTE off; the same setups go to 1-7 day contracts |
| C3 | the 4H must not be against the signal (direction gate) |
| C4 | volume fallback off (`[engines] volume_fallback = false`) |
| C5 | one alert per setup (symbol, direction, level) per day |
| C6 | no alert before 09:45 New York |

Measured on the 169 posted alerts of Oct 15-20 with R1-R3 applied: C1-C6 together give 45 signals, about +$9,300 and
53% wins (1 contract each); fixed percentages alone give -$11,306.
