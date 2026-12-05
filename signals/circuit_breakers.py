"""Persistent v2.7 trading-risk circuit breakers."""

import logging
from settings import ET

logger = logging.getLogger("v27_circuit_breakers")

STOP_OUTCOMES = {"INVALIDATED", "INVALIDATED_AFTER_T1", "PREMIUM_STOP"}


def has_consecutive_stopouts(outcomes, required):
    return len(outcomes) >= required and all(outcome in STOP_OUTCOMES for outcome in outcomes[:required])


def equity_drawdown_pct(returns_pct, capital_fraction_per_trade):
    equity, peak, worst = 1.0, 1.0, 0.0
    stake = float(capital_fraction_per_trade)
    if not 0 < stake <= 1:
        raise ValueError("capital_fraction_per_trade must be in (0, 1]")
    for result in returns_pct:
        equity *= max(0.0, 1.0 + stake * max(-100.0, float(result)) / 100.0)
        peak = max(peak, equity)
        if peak:
            worst = min(worst, (equity - peak) / peak)
    return -100.0 * worst


class V27CircuitBreakers:
    def __init__(self, cfg, store, calendar):
        self.store = store
        self.calendar = calendar
        self.strategy_window = cfg.int("v27_circuit_breakers", "strategy_window")
        self.strategy_drawdown = cfg.float("v27_circuit_breakers", "strategy_drawdown_pct")
        self.stake = cfg.float("v27_circuit_breakers", "capital_fraction_per_trade")
        self.session_loss = cfg.float("v27_circuit_breakers", "session_loss_pct")
        self.otm_stops = cfg.int("v27_circuit_breakers", "otm_consecutive_stops")
        self.otm_resume_wins = cfg.int("v27_circuit_breakers", "otm_resume_wins")
        self.ablation_window = cfg.int("v27_circuit_breakers", "ablation_window")
        self.ablation_drawdown = cfg.float("v27_circuit_breakers", "ablation_drawdown_pct")
        self.max_mark_age = cfg.float("gates", "max_chain_age_s")
        self._validate()

    def _validate(self):
        if (
            self.strategy_window < 1
            or self.ablation_window < 1
            or self.otm_stops < 1
            or self.otm_resume_wins < 1
        ):
            raise ValueError("v2.7 circuit-breaker windows/counts must be positive")
        if (
            self.strategy_drawdown <= 0
            or self.session_loss <= 0
            or self.ablation_drawdown <= 0
            or not 0 < self.stake <= 1
            or self.max_mark_age <= 0
        ):
            raise ValueError("v2.7 circuit-breaker limits must be positive percentages")

    @staticmethod
    def _return_pct(row):
        entry = row.get("opt_entry")
        exit_price = row.get("exit_price")
        if entry is None or entry <= 0 or exit_price is None:
            return None
        return max(-100.0, (float(exit_price) - float(entry)) / float(entry) * 100.0)

    def _engine_returns(self, engine):
        rows = self.store.query(
            "SELECT opt_entry, exit_price, last_opt_bid FROM signals WHERE kind='ENTRY' AND state='CLOSED' "
            "AND triggered_ts IS NOT NULL AND engine=? AND tier IS NOT NULL AND opt_entry IS NOT NULL "
            "AND exit_price IS NOT NULL "
            "ORDER BY closed_ts DESC LIMIT ?",
            (engine, self.strategy_window),
        )
        returns = []
        for row in reversed(rows):
            value = self._return_pct(row)
            if value is not None:
                returns.append(value)
        return returns

    def _strategy_reason(self, engine):
        returns = self._engine_returns(engine)
        if len(returns) < self.strategy_window:
            return None
        drawdown = equity_drawdown_pct(returns, self.stake)
        if drawdown >= self.strategy_drawdown:
            return "DRAWDOWN_35PCT_30TRADES"
        return None

    def _session_key(self, now):
        return "v27_session_loss:" + now.astimezone(ET).date().isoformat()

    def _session_loss_pct(self, now):
        local = now.astimezone(ET)
        session = self.calendar.session(local.date())
        if session is None:
            return 0.0
        start = int(session[0].timestamp())
        rows = self.store.query(
            "SELECT opt_entry, exit_price, last_opt_bid, last_opt_bid_ts, state FROM signals WHERE kind='ENTRY' "
            "AND created_ts>=? AND state IN ('ACTIVE','CLOSED') AND triggered_ts IS NOT NULL "
            "AND tier IS NOT NULL AND opt_entry IS NOT NULL "
            "AND (state='ACTIVE' OR exit_price IS NOT NULL)",
            (start,),
        )
        returns = []
        for row in rows:
            if row["state"] == "ACTIVE":
                if (
                    row.get("last_opt_bid_ts") is None
                    or now.timestamp() - row["last_opt_bid_ts"] > self.max_mark_age
                ):
                    continue
                marked = dict(row, exit_price=row.get("last_opt_bid"))
                value = self._return_pct(marked)
            else:
                value = self._return_pct(row)
            if value is not None:
                returns.append(value)
        return sum(returns)

    def _otm_suspended(self, now):
        state = self.store.kv_get("v27_otm_suspension")
        if not state:
            return False
        local_day = now.astimezone(ET).date().isoformat()
        if state.get("session_day") != local_day:
            self.store.kv_set("v27_otm_suspension", None)
            self.store.add_signal_event("SYSTEM", "OTM_RESUMED", {"reason": "NEXT_SESSION_OPEN",
                                                                   "session_day": local_day})
            return False
        since = int(state["suspended_ts"])
        rows = self.store.query(
            "SELECT outcome, t1_ts, closed_ts FROM signals WHERE kind='ENTRY' AND state='CLOSED' "
            "AND triggered_ts IS NOT NULL AND tier='OTM' "
            "AND closed_ts>? ORDER BY closed_ts ASC",
            (since,),
        )
        consecutive = 0
        for row in rows:
            if row.get("t1_ts") is not None or row.get("outcome") == "TARGET":
                consecutive += 1
                if consecutive >= self.otm_resume_wins:
                    self.store.kv_set("v27_otm_suspension", None)
                    self.store.add_signal_event("SYSTEM", "OTM_RESUMED", {
                        "reason": "TWO_T1_OR_TARGET_CLOSES",
                        "session_day": local_day,
                    })
                    return False
            else:
                consecutive = 0
        return True

    def _update_otm_suspension(self, now):
        if self.store.kv_get("v27_otm_suspension"):
            return
        rows = self.store.query(
            "SELECT outcome, closed_ts FROM signals WHERE kind='ENTRY' AND state='CLOSED' "
            "AND triggered_ts IS NOT NULL AND tier='OTM' "
            "ORDER BY closed_ts DESC LIMIT ?",
            (self.otm_stops,),
        )
        if has_consecutive_stopouts([row["outcome"] for row in rows], self.otm_stops):
            stamp = int(rows[0]["closed_ts"])
            state = {"suspended_ts": stamp, "session_day": now.astimezone(ET).date().isoformat()}
            self.store.kv_set("v27_otm_suspension", state)
            self.store.add_signal_event("SYSTEM", "OTM_SUSPENDED_CONSECUTIVE_STOPS", state)
            logger.warning("OTM entries suspended after %d consecutive stop-outs", self.otm_stops)

    def gate(self, engine, tier, now):
        """Return a reason code if the candidate is WATCH-only, else None."""
        local = now.astimezone(ET)
        if self.store.kv_get(self._session_key(local), False):
            return "CIRCUIT_BREAKER_SESSION_LOSS"
        loss = self._session_loss_pct(local)
        if loss <= -self.session_loss:
            self.store.kv_set(self._session_key(local), True)
            self.store.add_signal_event("SYSTEM", "CIRCUIT_BREAKER_SESSION_LOSS", {
                "session_day": local.date().isoformat(),
                "cumulative_return_pct": loss,
                "threshold_pct": -self.session_loss,
            })
            return "CIRCUIT_BREAKER_SESSION_LOSS"
        strategy_reason = self._strategy_reason(engine)
        if strategy_reason:
            return strategy_reason
        self._update_otm_suspension(local)
        suspended = self._otm_suspended(local)
        if tier == "OTM" and suspended:
            return "OTM_SUSPENDED_CONSECUTIVE_STOPS"
        return None

    def ablation_drawdown(self, engine):
        rows = self.store.query(
            "SELECT opt_entry, exit_price, last_opt_bid FROM signals WHERE kind='ENTRY' AND state='CLOSED' "
            "AND triggered_ts IS NOT NULL AND engine=? AND tier IS NOT NULL AND opt_entry IS NOT NULL "
            "AND exit_price IS NOT NULL "
            "ORDER BY closed_ts DESC LIMIT ?",
            (engine, self.ablation_window),
        )
        returns = []
        for row in reversed(rows):
            value = self._return_pct(row)
            if value is not None:
                returns.append(value)
        if len(returns) < self.ablation_window:
            return {"measured_trades": len(returns), "required_trades": self.ablation_window, "drawdown_pct": None,
                    "breached": False}
        drawdown = equity_drawdown_pct(returns, self.stake)
        return {"measured_trades": len(returns), "required_trades": self.ablation_window,
                "drawdown_pct": drawdown, "threshold_pct": self.ablation_drawdown,
                "breached": drawdown >= self.ablation_drawdown}
