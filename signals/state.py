"""Signal state machine: DISCOVERED -> WATCH -> CONFIRMED -> SENT -> ACTIVE -> CLOSED (TARGET, INVALIDATED,
TIMEOUT, NOT_TRIGGERED). Signals live in SQLite, so they survive restarts. Every change is logged in state_log and
followed by a reply to the original alert. A sent signal that never triggers closes as NOT_TRIGGERED and is not
counted as a trade.

Outcome names: NOT_TRIGGERED means the alert never became a trade; EXPIRY means it did become a trade and was
held to expiry. These used to be called EXPIRED and EXPIRY - two letters apart, meaning opposite things, and
easy to mis-sum in any report (Phase 1 defect 4). Rows written before 2026-11-07 still carry EXPIRED, so
LEGACY_OUTCOMES maps the old spelling and every reader accepts both.

Trigger: a completed bar of [trigger] trigger_tf closing beyond the trigger level (CALL above, PUT below) during
validity. VWAP does not affect production signal activation.
Before the trigger: a completed stop bar closing beyond the invalidation level cancels the alert. The stop bar is
[risk] stop_tf (15 minutes) for every contract and [risk] zero_dte_stop_tf (5 minutes) for same-day contracts
(Bader, Oct 15).
After the trigger (Bader, call 9: stop and targets on the contract price, same logic): the targets are reached
when the contract mid is at or above the contract target (checked every minute); the stop is hit when the
contract mid at a completed stop_tf close is at or below the contract stop. Signals stored without contract
levels keep the underlying rules (1-minute highs or lows for the targets, stop_tf close for the stop).
Time stop: target 1 not reached within time_stop_bars 15-minute bars after the trigger."""

import logging
import time
from datetime import datetime, timedelta

from core.bars import TF_MINUTES
from core.market_calendar import CLOCK
from options.chain import age_s, spread_pct
from settings import ET

logger = logging.getLogger("state")

# the contract stop reads the mid in the first cycles after a stop_tf bar closes, so the mid stands for that close
STOP_READ_S = 150

# A sent alert that never triggered. Renamed from EXPIRED, which differed from EXPIRY ("entered and held to
# expiry") by two letters while meaning the opposite. Historical rows keep the old value, so readers must
# accept both: use NOT_TRIGGERED | LEGACY_OUTCOMES["EXPIRED"] rather than a bare string comparison.
NOT_TRIGGERED = "NOT_TRIGGERED"
LEGACY_OUTCOMES = {"EXPIRED": NOT_TRIGGERED}

# The closing outcomes that owe the subscriber a message: outcome -> (follow-up to send, message kinds that
# already satisfy it). _resend_missing retries each one until the `messages` table shows it was delivered.
# TARGET matters most - it is the instruction to take the profit.
# Two kinds satisfy an invalidation because two paths produce it: the underlying rule replies "invalidated",
# while the contract stop replies "stop" (_contract_exits). Treating only one of them as proof of delivery
# would have made this sweep re-send 258 October messages that did go out.
CLOSING_MESSAGE = {
    "TARGET": ("followup_target2", ("target2",)),
    "TIMEOUT": ("followup_timeout", ("timeout",)),
    NOT_TRIGGERED: ("followup_expired", ("expired",)),
    "EXPIRED": ("followup_expired", ("expired",)),          # rows written before the rename
    "INVALIDATED": ("followup_invalidated", ("invalidated", "stop")),
    "INVALIDATED_AFTER_T1": ("followup_invalidated", ("invalidated", "stop")),
    "INVALIDATED_BEFORE_TRIGGER": ("followup_invalidated", ("invalidated",)),
    "PREMIUM_STOP": ("followup_stop", ("stop",)),
    "EOD_CLOSE_1545_LE_7DTE": ("followup_eod", ("eod",)),
}
# EXPIRY and T1_THEN_EXPIRY are deliberately absent: the expiry branch sends no follow-up at all today, and
# adding one would be a change to what subscribers receive, not a repair of a lost message.


class SignalManager:
    def __init__(self, cfg, store, bars, ib, chain_fetcher, telegram, formatter, universe):
        self.store = store
        self.bars = bars
        self.ib = ib
        self.chain = chain_fetcher
        self.tg = telegram
        self.fmt = formatter
        self.universe = universe
        self.trigger_tf = cfg.str("trigger", "trigger_tf")
        self.stop_tf = cfg.str("risk", "stop_tf")
        self.zero_stop_tf = cfg.str("risk", "zero_dte_stop_tf")
        self._stop_checked = {}  # signal id -> start of the last stop bar checked against the contract stop
        self._last_bid = {}      # signal id -> the last contract BID seen, for the bid-based exit value
        self._last_quote_ts = {}
        self.v27_enabled = cfg.bool("v27_routing", "enabled")
        self.max_chain_age = cfg.float("gates", "max_chain_age_s")
        self.zero_dte_spread_max = cfg.float("gates", "zero_dte_spread_max")
        self.other_spread_max = cfg.float("gates", "spread_max")

    def stop_tf_for(self, trade_type):
        """The bar whose close decides the stop: 5 minutes for same-day contracts, stop_tf for the others."""
        return self.zero_stop_tf if trade_type == "zero_dte" else self.stop_tf

    @staticmethod
    def eod_close_required(expiration, now):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        expiry_day = datetime.strptime(expiration, "%Y%m%d").date()
        remaining_dte = (expiry_day - now.astimezone(ET).date()).days
        local = now.astimezone(ET)
        return (local.hour, local.minute) >= (15, 45) and remaining_dte <= 7

    def open_signals(self):
        return self.store.query("SELECT * FROM signals WHERE kind='ENTRY' AND state IN ('SENT', 'ACTIVE')")

    def _set(self, sig, new_state, note, **fields):
        event_details = {"from_state": sig["state"], "to_state": new_state, "note": note, **fields}
        fields["state"] = new_state
        cols = ", ".join("%s=?" % k for k in fields)
        self.store.execute("UPDATE signals SET %s WHERE id=?" % cols, list(fields.values()) + [sig["id"]])
        self.store.log_state(sig["id"], sig["state"], new_state, note)
        add_event = getattr(self.store, "add_signal_event", None)
        if add_event:
            if new_state == "ACTIVE" and fields.get("t1_ts") is not None:
                event_type = "T1_HIT"
            elif fields.get("outcome") == "TARGET":
                event_type = "T2_HIT"
            else:
                event_type = fields.get("outcome") or "STATE_TRANSITION"
            add_event(sig["id"], event_type, event_details)
        logger.info("Signal %s %s -> %s (%s)", sig["id"], sig["state"], new_state, note)
        sig.update(fields)

    async def _follow(self, sig, template, extra):
        right = self.fmt.labels["right"][sig["direction"]]
        cross = self.fmt.labels["cross"][sig["direction"]]
        stop_label = self.fmt.labels["stop_tf"][self.stop_tf_for(sig.get("trade_type"))]
        values = {"symbol": sig["symbol"], "right_en": right["en"], "right_ar": right["ar"],
                  "trigger_tf": self.trigger_tf, "stop_tf_en": stop_label["en"], "stop_tf_ar": stop_label["ar"],
                  "cross_en": cross["en"], "cross_ar": cross["ar"], "cross_back_en": cross["back_en"],
                  "cross_back_ar": cross["back_ar"], "trigger": "%.2f" % sig["trigger_level"],
                  "invalidation": "%.2f" % sig["invalidation"], "target1": "%.2f" % sig["target1"],
                  "target2": "%.2f" % sig["target2"], "valid_min": "%.0f" % ((sig["valid_until"] - sig["created_ts"]) / 60),
                  "bars": sig["time_stop_bars"]}
        if sig.get("opt_stop") is not None:
            values.update({"opt_stop": "%.2f" % sig["opt_stop"], "goal1": "$%.2f" % sig["opt_target1"],
                           "goal2": "$%.2f" % sig["opt_target2"]})
        else:
            values.update({"goal1": values["target1"], "goal2": values["target2"]})
        values.update(extra)
        text = self.fmt.render(template, values)
        kind = template.replace("followup_", "")
        message_id = await self.tg.send(sig["channel"], kind, text, signal_id=sig["id"],
                                        reply_to=sig["message_id"])
        if message_id is None:
            # Telegram.send() logs the error and returns None, so a failed follow-up used to vanish without trace:
            # the state change was already committed and nothing ever retried the message. One October target-2
            # close was lost that way (Phase 1 defect 2). _resend_missing retries it from the database.
            logger.error("Follow-up %s for %s was not delivered", kind, sig["id"])
        return message_id

    async def _option_mid(self, sig):
        """The contract mid, and the bid stashed for `_track_option`.

        The bid is what a long position is actually worth on exit; recording only the mid flatters every
        result by about half a spread, which is why the strategy guard needs it.
        """
        quote = await self.chain.quote(sig["root"], sig["expiration"], sig["strike"], sig["opt_right"])
        if not quote or quote.get("bid") is None or quote.get("ask") is None:
            return None
        bid, ask = float(quote["bid"]), float(quote["ask"])
        age = age_s(quote.get("quote_ts"))
        row = {"bid": bid, "ask": ask}
        spread_limit = self.zero_dte_spread_max if sig.get("trade_type") == "zero_dte" \
            else self.other_spread_max
        if bid <= 0 or ask <= bid or age is None or age < 0 or age > self.max_chain_age or \
                spread_pct(row) is None or spread_pct(row) > spread_limit:
            logger.warning("Ignoring invalid/stale option quote for signal %s (age=%s, bid=%s, ask=%s)",
                           sig["id"], age, bid, ask)
            return None
        self._last_bid[sig["id"]] = bid
        self._last_quote_ts[sig["id"]] = quote["quote_ts"]
        return (quote["bid"] + quote["ask"]) / 2.0

    def _opt_text(self, sig, mid):
        if mid is None or not sig.get("option_mid_at_alert"):
            return {"opt_mid": "n/a", "opt_change": "n/a"}
        change = (mid / sig["option_mid_at_alert"] - 1.0) * 100.0
        return {"opt_mid": "%.2f" % mid, "opt_change": "%+.0f%%" % change}

    async def update(self, quotes=True):
        """Advance every open entry signal once per cycle. One bad signal never stops the others.
        quotes=False (Theta Terminal not ready) skips the option quotes so the level checks are not delayed."""
        now = CLOCK.now()
        now_ts = time.time()
        try:
            await self._resend_missing(now_ts)
        except Exception:  # a failed resend must never hold up the live signals
            logger.exception("Resend of missing closing messages failed")
        for sig in self.open_signals():
            try:
                await self._advance(sig, now, now_ts, quotes)
            except Exception:  # keep tracking the other signals
                logger.exception("Signal %s update failed", sig.get("id"))

    async def _resend_missing(self, now_ts, lookback_h=24):
        """Re-send closing messages that never reached Telegram.

        A send can fail (network, flood control, a bad request) after the close has already been committed, and
        nothing used to retry it: in October one signal reached target 2, logged both transitions and closed,
        and the subscriber was never told to take the profit (Phase 1 defect 2). The `messages` table is the
        authority, so this survives a restart and cannot send twice - a delivered message leaves a row there,
        and that row stops the retry.
        """
        since = int(now_ts - lookback_h * 3600)
        rows = self.store.query(
            "SELECT * FROM signals WHERE kind='ENTRY' AND state='CLOSED' AND closed_ts>=? AND outcome IN (%s)"
            % ",".join("?" * len(CLOSING_MESSAGE)), (since,) + tuple(sorted(CLOSING_MESSAGE)))
        for sig in rows:
            entry = CLOSING_MESSAGE.get(sig.get("outcome"))
            if not entry:
                continue
            template, accepted = entry
            placed = self.store.query(
                "SELECT 1 FROM messages WHERE signal_id=? AND kind IN (%s) LIMIT 1" % ",".join("?" * len(accepted)),
                (sig["id"],) + tuple(accepted))
            if placed:
                continue
            # a stopped contract gets the stop wording it would have had live
            if sig.get("opt_stop") is not None and template == "followup_invalidated" and sig.get("triggered_ts"):
                template = "followup_stop"
            logger.warning("Re-sending the %s message for %s (outcome %s, never delivered)",
                           template.replace("followup_", ""), sig["id"], sig["outcome"])
            extra = self._opt_text(sig, sig.get("last_opt_mid"))
            if sig["outcome"] == "EOD_CLOSE_1545_LE_7DTE":
                expiry = datetime.strptime(sig["expiration"], "%Y%m%d").date()
                extra.update({
                    "dte": (expiry - datetime.fromtimestamp(sig["closed_ts"], ET).date()).days,
                    "exit_reason": sig["outcome"],
                })
            elif sig["outcome"] == "PREMIUM_STOP":
                extra["opt_stop"] = "%.2f" % (
                    sig["opt_entry"] * (1.0 - sig["premium_stop_pct"])
                )
            await self._follow(sig, template, extra)

    @staticmethod
    def _first_break(mstop, sig, sign, floor):
        """Start time of the FIRST stop bar at or after `floor` whose close breaks the invalidation level.

        Scanning instead of testing the latest bar is the whole of fix 1.4: a cycle that is skipped, delayed or
        spent on another symbol used to lose those bars permanently, because the next cycle looked only at its
        own last bar. Returns None when nothing has broken. `bars.get` returns completed bars only.
        """
        if mstop is None or not len(mstop) or sig.get("invalidation") is None:
            return None
        frame = mstop[mstop.index >= floor]
        if frame.empty:
            return None
        closes = frame["close"].astype(float)
        broken = closes[sign * (closes - sig["invalidation"]) < 0]
        return broken.index[0] if len(broken) else None

    async def _advance(self, sig, now, now_ts, quotes=True):
        symbol = sig["symbol"]
        sign = 1 if sig["direction"] == "CALL" else -1
        m1 = self.bars.get(symbol, "1m")
        m5 = self.bars.get(symbol, self.trigger_tf)
        m15 = self.bars.get(symbol, "15m")
        stop_tf = self.stop_tf_for(sig.get("trade_type"))
        mstop = self.bars.get(symbol, stop_tf)
        since = datetime.fromtimestamp(sig["created_ts"], ET)
        after_1m = m1[m1.index >= since.replace(second=0, microsecond=0)]
        mid = await self._option_mid(sig) if quotes else None
        if mid is not None:
            self._track_option(sig, mid)
        if not after_1m.empty:
            self._track_underlying(sig, after_1m)
        # EVERY stop bar since the alert is checked, not only the most recent one. Testing `mstop.iloc[-1]`
        # alone meant a skipped or delayed cycle dropped the bar that broke the level and never looked at it
        # again, which left dead alerts live for up to 25 minutes in October (Phase 1 defect 3). The first
        # completed breaking bar is what counts, so the cancellation is stamped by the break and not by the cycle
        # that happened to notice it.
        invalid_hit = self._first_break(mstop, sig, sign, since.replace(second=0, microsecond=0)) is not None
        if sig["state"] == "SENT":
            last5 = m5.iloc[-1] if len(m5) else None
            last5_start = m5.index[-1] if len(m5) else None
            # Only completed trigger bars after the alert and within validity count; validity is tested on the
            # bar's close time, not on the processing time.
            last5_end = last5_start + timedelta(minutes=TF_MINUTES[self.trigger_tf]) if last5 is not None else None
            triggered = last5 is not None and last5_end > since and \
                sign * (float(last5["close"]) - sig["trigger_level"]) > 0
            if triggered and last5_end.timestamp() <= sig["valid_until"]:
                self._set(sig, "ACTIVE", "trigger hit", triggered_ts=int(now_ts))
                await self._follow(sig, "followup_triggered", dict(self._opt_text(sig, mid),
                                                                   price="%.2f" % float(last5["close"])))
            elif invalid_hit:
                self._set(sig, "CLOSED", "invalidated before trigger", closed_ts=int(now_ts),
                          outcome="INVALIDATED_BEFORE_TRIGGER")
                await self._follow(sig, "followup_invalidated", {})
            elif now_ts > sig["valid_until"]:
                self._set(sig, "CLOSED", "not triggered in time", closed_ts=int(now_ts),
                          outcome=NOT_TRIGGERED)
                await self._follow(sig, "followup_expired", {})
            return
        # ACTIVE
        expiry_day = datetime.strptime(sig["expiration"], "%Y%m%d").date()
        remaining_dte = (expiry_day - now.date()).days
        if self.eod_close_required(sig["expiration"], now):
            exit_bid = self._last_bid.get(sig["id"]) if mid is not None else None
            self._set(
                sig,
                "CLOSED",
                "mandatory 15:45 New York end-of-day close",
                closed_ts=int(now_ts),
                outcome="EOD_CLOSE_1545_LE_7DTE",
                close_reason="EOD_CLOSE_1545_LE_7DTE",
                exit_price=exit_bid,
            )
            await self._follow(sig, "followup_eod", {
                **self._opt_text(sig, mid),
                "dte": remaining_dte,
                "exit_reason": "EOD_CLOSE_1545_LE_7DTE",
            })
            return
        trig_time = datetime.fromtimestamp(sig["triggered_ts"], ET)
        trig_min = trig_time.replace(second=0, microsecond=0)
        if sig.get("opt_stop") is not None:
            if await self._contract_exits(sig, mid, self._last_bid.get(sig["id"]), mstop, stop_tf,
                                          trig_min, now, now_ts):
                return
        else:
            active_1m = m1[m1.index >= trig_min]
            extreme = None
            if not active_1m.empty:
                extreme = float(active_1m["high"].max()) if sign > 0 else float(active_1m["low"].min())
            if extreme is not None and not sig["t1_ts"] and sign * (extreme - sig["target1"]) >= 0:
                self._set(sig, "ACTIVE", "target 1 reached", t1_ts=int(now_ts))
                await self._follow(sig, "followup_target1", self._opt_text(sig, mid))
            if extreme is not None and sign * (extreme - sig["target2"]) >= 0:
                self._set(sig, "CLOSED", "target 2 reached", closed_ts=int(now_ts), outcome="TARGET",
                          close_reason="T2_HIT", exit_price=self._last_bid.get(sig["id"]))
                await self._follow(sig, "followup_target2", self._opt_text(sig, mid))
                return
            # scanned again from the trigger minute: a break before the trigger must not hide a later one
            if self._first_break(mstop, sig, sign, trig_min) is not None:
                outcome = "INVALIDATED_AFTER_T1" if sig["t1_ts"] else "INVALIDATED"
                self._set(sig, "CLOSED", "invalidated", closed_ts=int(now_ts), outcome=outcome,
                          close_reason="UNDERLYING_STOP", exit_price=self._last_bid.get(sig["id"]))
                await self._follow(sig, "followup_invalidated", {})
                return
        bars_since = len(m15[m15.index >= trig_min])
        if not sig["t1_ts"] and bars_since >= sig["time_stop_bars"]:
            self._set(sig, "CLOSED", "time stop", closed_ts=int(now_ts), outcome="TIMEOUT",
                      close_reason="TIMEOUT", exit_price=self._last_bid.get(sig["id"]))
            await self._follow(sig, "followup_timeout", self._opt_text(sig, mid))
            return
        if now.date() > expiry_day or (now.date() == expiry_day and now.hour >= 16):
            self._set(sig, "CLOSED", "contract expired", closed_ts=int(now_ts),
                      outcome="T1_THEN_EXPIRY" if sig["t1_ts"] else "EXPIRY",
                      close_reason="EXPIRY", exit_price=self._last_bid.get(sig["id"]))

    async def _contract_exits(self, sig, mid, bid, mstop, stop_tf, trig_min, now, now_ts):
        """Targets and stop on the contract price. The stop uses the stop bars (stop_tf) that start at or after the
        trigger minute, as the underlying rule does, and each bar is checked once. Returns True when closed."""
        if mid is None:
            return False
        if self.v27_enabled and sig.get("premium_stop_pct") is not None and sig.get("opt_entry"):
            stop_events = []
            broken = self._first_break(mstop, sig, 1 if sig["direction"] == "CALL" else -1, trig_min)
            if broken is not None:
                bar = mstop.loc[broken]
                bar_close = broken + timedelta(minutes=TF_MINUTES[stop_tf])
                stop_events.append((
                    bar_close.timestamp(),
                    "UNDERLYING_STOP",
                    sig["invalidation"],
                    float(bar["close"]),
                    max(0.0, (now.timestamp() - bar_close.timestamp()) * 1000.0),
                ))
            premium_stop = sig["opt_entry"] * (1.0 - sig["premium_stop_pct"])
            if bid is not None and bid <= premium_stop:
                quote_ts = self._last_quote_ts.get(sig["id"])
                observed_at = quote_ts.timestamp() if quote_ts is not None else now.timestamp()
                latency_ms = max(0.0, (now_ts - observed_at) * 1000.0)
                stop_events.append((
                    observed_at, "PREMIUM_STOP", premium_stop, bid, latency_ms,
                ))
            if stop_events:
                _stamp, reason, trigger_price, exit_price, latency_ms = min(stop_events, key=lambda event: event[0])
                if reason == "UNDERLYING_STOP":
                    outcome = "INVALIDATED_AFTER_T1" if sig["t1_ts"] else "INVALIDATED"
                else:
                    outcome = "PREMIUM_STOP"
                if sig.get("expiry_bucket") == "0DTE":
                    reason = "EARLY_0DTE_UNDERLYING_STOP" if reason == "UNDERLYING_STOP" \
                        else "EARLY_0DTE_BID_STOP"
                self._close_with_telemetry(
                    sig, outcome, reason, int(now_ts), trigger_price, exit_price, latency_ms
                )
                if outcome.startswith("INVALIDATED"):
                    await self._follow(sig, "followup_invalidated", {})
                else:
                    await self._follow(sig, "followup_stop", {
                        **self._opt_text(sig, mid),
                        "opt_stop": "%.2f" % premium_stop,
                    })
                self._stop_checked.pop(sig["id"], None)
                return True
        exit_value = bid if bid is not None else mid
        if not sig["t1_ts"] and exit_value >= sig["opt_target1"]:
            self._set(sig, "ACTIVE", "contract target 1 reached", t1_ts=int(now_ts))
            await self._follow(sig, "followup_target1", self._opt_text(sig, mid))
        if exit_value >= sig["opt_target2"]:
            self._set(sig, "CLOSED", "contract target 2 reached", closed_ts=int(now_ts), outcome="TARGET",
                      close_reason="T2_HIT", exit_price=bid)
            await self._follow(sig, "followup_target2", self._opt_text(sig, mid))
            self._stop_checked.pop(sig["id"], None)
            return True
        if mstop.empty:
            return False
        bar_start = mstop.index[-1]
        bar_end = bar_start + timedelta(minutes=int(stop_tf.rstrip("m")))
        if bar_start < trig_min or (now - bar_end).total_seconds() > STOP_READ_S or \
                self._stop_checked.get(sig["id"]) == bar_start:
            return False
        self._stop_checked[sig["id"]] = bar_start
        stop_value = bid if self.v27_enabled else mid
        if stop_value > sig["opt_stop"]:
            return False
        outcome = "INVALIDATED_AFTER_T1" if sig["t1_ts"] else "INVALIDATED"
        self._set(sig, "CLOSED", "contract stop (%s close)" % stop_tf, closed_ts=int(now_ts), outcome=outcome)
        await self._follow(sig, "followup_stop", self._opt_text(sig, mid))
        self._stop_checked.pop(sig["id"], None)
        return True

    def _event(self, sig, event_type, details):
        add_event = getattr(self.store, "add_signal_event", None)
        if add_event:
            add_event(sig["id"], event_type, details)

    def _close_with_telemetry(self, sig, outcome, reason, now_ts, trigger_price, subsequent_price, latency_ms):
        price_diff_pct = None
        if trigger_price and subsequent_price is not None:
            price_diff_pct = (subsequent_price - trigger_price) / trigger_price * 100.0
        valid, validation_reason = self.universe.validate_alert_symbol(sig["symbol"])
        self._set(
            sig,
            "CLOSED",
            reason,
            closed_ts=now_ts,
            outcome=outcome,
            close_reason=reason,
            exit_price=subsequent_price,
            alert_trigger_price=trigger_price,
            subsequent_available_price=subsequent_price,
            price_diff_pct=price_diff_pct,
            exit_latency_ms=latency_ms,
        )
        self._event(sig, "STOP_TELEMETRY", {
            "outcome": outcome,
            "close_reason": reason,
            "alert_trigger_price": trigger_price,
            "subsequent_available_price": subsequent_price,
            "price_diff_pct": price_diff_pct,
            "exit_latency_ms": latency_ms,
            "canonical_ticker": valid,
            "ticker_validation_reason": validation_reason,
        })
        if reason.startswith("EARLY_0DTE_"):
            self._event(sig, reason, {
                "outcome": outcome,
                "alert_trigger_price": trigger_price,
                "subsequent_available_price": subsequent_price,
                "price_diff_pct": price_diff_pct,
                "exit_latency_ms": latency_ms,
                "canonical_ticker": valid,
                "ticker_validation_reason": validation_reason,
            })

    def _track_underlying(self, sig, frame):
        base = sig["underlying_at_alert"]
        if not base:
            return
        hi, lo = float(frame["high"].max()), float(frame["low"].min())
        if sig["direction"] == "CALL":
            mfe, mae = (hi - base) / base * 100.0, (lo - base) / base * 100.0
        else:
            mfe, mae = (base - lo) / base * 100.0, (base - hi) / base * 100.0
        # 1-minute bars cover today only, so keep the best and worst across the days the signal is open
        if sig.get("mfe_und") is not None:
            mfe = max(mfe, sig["mfe_und"])
        if sig.get("mae_und") is not None:
            mae = min(mae, sig["mae_und"])
        self.store.execute("UPDATE signals SET mfe_und=?, mae_und=? WHERE id=?",
                           (round(mfe, 3), round(mae, 3), sig["id"]))

    def _track_option(self, sig, mid):
        base = sig["option_mid_at_alert"]
        if not base:
            return
        change = (mid / base - 1.0) * 100.0
        mfe = max(sig["mfe_opt"] if sig["mfe_opt"] is not None else change, change)
        mae = min(sig["mae_opt"] if sig["mae_opt"] is not None else change, change)
        bid = self._last_bid.get(sig["id"])
        quote_ts = self._last_quote_ts.get(sig["id"])
        bid_ts = int(quote_ts.timestamp()) if quote_ts is not None else None
        self.store.execute(
            "UPDATE signals SET mfe_opt=?, mae_opt=?, last_opt_mid=?, last_opt_bid=?, last_opt_bid_ts=? WHERE id=?",
            (round(mfe, 2), round(mae, 2), mid, bid, bid_ts, sig["id"]),
        )
        sig["mfe_opt"], sig["mae_opt"] = mfe, mae
