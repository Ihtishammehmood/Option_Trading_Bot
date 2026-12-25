"""Signal identity, de-duplication/cooldown, expiry, invalidation and observed-level monitoring."""
from __future__ import annotations
import hashlib
import logging
import pandas as pd
from src.core.config import AppConfig
from src.live.scheduler import MarketCalendar, NY
from src.live.state_manager import StateManager
from src.notifications.notification_manager import NotificationManager

log = logging.getLogger("strategy")
LIVE_STATUSES = ("GENERATED", "QUEUED", "SENDING", "DELIVERED")


def make_signal_id(strategy: str, symbol: str, direction: str, contract: str, bar_end) -> str:
    """Deterministic: re-processing the same bar after a restart can never create a second signal."""
    h = hashlib.sha1(f"{strategy}|{symbol}|{direction}|{contract}|{bar_end}".encode()).hexdigest()[:8].upper()
    return f"{symbol}-{pd.Timestamp(bar_end):%Y%m%d-%H%M}-{'C' if direction == 'BULLISH' else 'P'}-{h}"


class SignalManager:
    def __init__(self, cfg: AppConfig, state: StateManager, notifier: NotificationManager, calendar: MarketCalendar):
        self.cfg, self.live, self.s, self.n, self.cal = cfg, cfg.live, state, notifier, calendar

    def dedupe_key(self, symbol, direction, contract) -> str:
        return f"{self.cfg.strategy.name}:{self.cfg.strategy.version}:{symbol}:{direction}:{contract}"

    def check_duplicate(self, symbol, direction, contract, now: pd.Timestamp) -> str | None:
        """Reason string if this signal must be suppressed, else None."""
        if not self.live.signal_deduplication_enabled:
            return None
        if self.s.recent_signal_by_key(self.dedupe_key(symbol, direction, contract), now - pd.Timedelta(minutes=self.live.dedupe_minutes)):
            return "duplicate_signal_within_dedupe_period"
        prev = self.s.recent_signal_for(symbol, direction, now - pd.Timedelta(minutes=self.live.signal_cooldown_minutes))
        if prev:
            return f"cooldown_active(previous={prev['signal_id']})"
        return None

    def valid_until(self, now: pd.Timestamp) -> pd.Timestamp:
        end = now + pd.Timedelta(minutes=self.live.signal_validity_minutes)
        s = self.cal.session(now.tz_convert(NY).date())
        return min(end, s[1].tz_convert("UTC")) if s else end

    def persist_and_notify(self, payload: dict, now: pd.Timestamp, valid_until: pd.Timestamp) -> list[int]:
        """Order matters: (1) save signal, (2) queue Telegram. The signal exists in the DB regardless of delivery outcome."""
        ok = self.s.insert_signal(dict(signal_id=payload["signal_id"], created_at=now, symbol=payload["symbol"], direction=payload["direction"],
                                       signal_type=payload["signal_type"], strategy_version=payload["strategy_version"], contract_id=payload["contract_id"],
                                       status="GENERATED", dedupe_key=self.dedupe_key(payload["symbol"], payload["direction"], payload["contract_id"]),
                                       valid_until=valid_until, payload=payload, config_hash=payload.get("config_hash", "")))
        if not ok:
            return []
        ids = self.n.notify_signal(payload, now, valid_until)
        if ids:
            self.s.set_signal_status(payload["signal_id"], "QUEUED")
        self.s.audit(now, "SIGNAL_GENERATED", {"signal_id": payload["signal_id"], "notification_ids": ids})
        return ids

    # ------------------------------------------------------------------ monitoring of already-sent signals
    def monitor(self, now: pd.Timestamp, views: dict[str, dict]) -> list[dict]:
        """views[symbol] = {spot, regime, chain(DataFrame|None), chain_error(bool)}. Returns list of state changes."""
        changes = []
        et = now.tz_convert(NY)
        sess = self.cal.session(et.date())
        for sig in self.s.active_signals():
            if sig["status"] not in LIVE_STATUSES:
                continue
            sid, p, sym = sig["signal_id"], sig["payload"], sig["symbol"]
            delivered = sig["status"] == "DELIVERED"
            reason = None
            if now > pd.Timestamp(sig["valid_until"]):
                self.s.set_signal_status(sid, "EXPIRED", "validity_window_ended")
                if delivered: self.n.notify_expired(sig, now)
                changes.append({"signal_id": sid, "change": "EXPIRED"}); continue
            v = views.get(sym, {})
            if not sess or now >= sess[1].tz_convert("UTC"):
                reason = "market_closed"
            elif v.get("spot") is not None and self._breached(p, v["spot"]):
                reason = "underlying_invalidation_level_reached (observed)"
            elif self.live.invalidate_on_regime_change and v.get("regime") and v["regime"] != p["direction"]:
                reason = f"market_regime_changed_to_{v['regime']}"
            elif v.get("chain") is not None:
                row = v["chain"][v["chain"]["contract_id"] == sig["contract_id"]]
                if row.empty:
                    reason = "selected_contract_unavailable"
                else:
                    age = (et.tz_localize(None) - pd.Timestamp(row["quote_timestamp"].iloc[0])).total_seconds()
                    if age > self.live.signal_quote_stale_seconds:
                        reason = f"option_quote_stale({age:.0f}s)"
                    else:
                        self._level_events(sig, row.iloc[0], now)
            if reason:
                self.s.set_signal_status(sid, "INVALIDATED", reason)
                if delivered:                                       # never tell the user about an alert they were never sent
                    self.n.notify_invalidated(sig, reason, now)
                self.s.audit(now, "SIGNAL_INVALIDATED", {"signal_id": sid, "reason": reason})
                changes.append({"signal_id": sid, "change": "INVALIDATED", "reason": reason})
        return changes

    @staticmethod
    def _breached(p: dict, spot: float) -> bool:
        lvl = p.get("underlying_invalidation")
        if lvl is None: return False
        return spot < lvl if p["direction"] == "BULLISH" else spot > lvl

    def _level_events(self, sig: dict, row: pd.Series, now: pd.Timestamp):
        """OBSERVED option price levels only - the bot never trades, so these are never reported as fills or executed exits."""
        p = sig["payload"]
        px = (row["bid"] + row["ask"]) / 2
        for key, lvl, txt in (
            ("target_4_observed", p.get("tp4"), "T4"),
            ("target_3_observed", p.get("tp3"), "T3"),
            ("target_2_observed", p.get("tp2", p.get("t2")), "T2"),
            ("target_1_observed", p.get("tp1", p.get("t1")), "T1"),
        ):
            if lvl is not None and px >= lvl:
                if self.s.add_signal_event(sig["signal_id"], key, now, f"mid={px:.2f} level={lvl:.2f}"):
                    self.n.notify_level(sig, f"{txt} level observed", f"option mid {px:.2f} >= {txt} reference {lvl:.2f}", now)
                break
        stop = p.get("option_stop")
        if stop is not None and px <= stop:
            if self.s.add_signal_event(sig["signal_id"], "option_stop_observed", now, f"mid={px:.2f} level={stop:.2f}"):
                self.n.notify_level(sig, "option stop reference observed", f"option mid {px:.2f} <= stop reference {stop:.2f}", now)
