"""Explicit system state machine + provider health tracking. New signals are only allowed in READY/RUNNING."""
from __future__ import annotations
import logging
from enum import Enum
import pandas as pd
from src.live.state_manager import StateManager
from src.notifications.notification_manager import NotificationManager

log = logging.getLogger("app")


class SystemState(str, Enum):
    STARTING = "STARTING"; CONNECTING = "CONNECTING"; READY = "READY"; RUNNING = "RUNNING"; DEGRADED = "DEGRADED"
    HALTED = "HALTED"; SHUTTING_DOWN = "SHUTTING_DOWN"; STOPPED = "STOPPED"


ALLOWED = {
    SystemState.STARTING: {SystemState.CONNECTING, SystemState.HALTED, SystemState.SHUTTING_DOWN, SystemState.STOPPED},
    SystemState.CONNECTING: {SystemState.READY, SystemState.DEGRADED, SystemState.HALTED, SystemState.SHUTTING_DOWN},
    SystemState.READY: {SystemState.RUNNING, SystemState.DEGRADED, SystemState.HALTED, SystemState.SHUTTING_DOWN},
    SystemState.RUNNING: {SystemState.DEGRADED, SystemState.HALTED, SystemState.READY, SystemState.SHUTTING_DOWN},
    SystemState.DEGRADED: {SystemState.RUNNING, SystemState.READY, SystemState.HALTED, SystemState.CONNECTING, SystemState.SHUTTING_DOWN},
    SystemState.HALTED: {SystemState.CONNECTING, SystemState.SHUTTING_DOWN},
    SystemState.SHUTTING_DOWN: {SystemState.STOPPED},
    SystemState.STOPPED: {SystemState.STARTING},
}
SIGNAL_STATES = {SystemState.READY, SystemState.RUNNING}


class HealthMonitor:
    def __init__(self, state: StateManager, notifier: NotificationManager):
        self.s, self.n = state, notifier
        self.state = SystemState.STARTING
        self.reason = ""
        self.providers: dict[str, dict] = {}
        self.stale: set[str] = set()
        self.s.set_system_state(pd.Timestamp.now(tz="UTC"), self.state.value, "init")

    def transition(self, new: SystemState, reason: str, now: pd.Timestamp) -> bool:
        if new == self.state:
            return True
        if new not in ALLOWED[self.state]:
            log.error("illegal state transition %s -> %s (%s)", self.state.value, new.value, reason)
            return False
        log.info("state %s -> %s (%s)", self.state.value, new.value, reason)
        self.state, self.reason = new, reason
        self.s.set_system_state(now, new.value, reason)
        return True

    @property
    def can_signal(self) -> bool:
        return self.state in SIGNAL_STATES and not self.stale_blocking

    stale_blocking = False

    def provider_ok(self, name: str, now):
        p = self.providers.setdefault(name, {"ok": True, "fails": 0})
        was_down = not p["ok"]
        p.update(ok=True, fails=0)
        if was_down:
            log.info("provider %s recovered", name)
            self._recompute(now)

    def provider_fail(self, name: str, detail: str, now):
        p = self.providers.setdefault(name, {"ok": True, "fails": 0})
        p["ok"] = False; p["fails"] += 1; p["detail"] = detail
        self.n.notify_system("provider_disconnected", f"Data provider problem: {name}", detail, now, name, "🔌")
        self._recompute(now)

    def data_stale(self, symbol: str, detail: str, now, blocking: bool):
        self.stale.add(symbol)
        self.n.notify_system("data_stale", f"Stale market data: {symbol}", detail, now, symbol, "⏱️")
        if blocking:
            self.stale_blocking = True
        self._recompute(now)

    def data_fresh_cycle(self, now):
        self.stale.clear(); self.stale_blocking = False
        self._recompute(now)

    def _recompute(self, now):
        down = [k for k, v in self.providers.items() if not v["ok"]]
        if self.state in (SystemState.HALTED, SystemState.SHUTTING_DOWN, SystemState.STOPPED, SystemState.STARTING, SystemState.CONNECTING):
            return
        if down or self.stale_blocking:
            self.transition(SystemState.DEGRADED, f"providers_down={down} stale={sorted(self.stale)}", now)
        elif self.state == SystemState.DEGRADED:
            self.transition(SystemState.RUNNING, "recovered", now)
