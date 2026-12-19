"""Persistent Telegram delivery worker (SQLite-backed queue). Never blocks the strategy: runs as a background asyncio task."""
from __future__ import annotations
import asyncio
import logging
import pandas as pd
from src.core.config import LiveConfig
from src.live.state_manager import StateManager
from src.notifications.telegram import TelegramClient

log = logging.getLogger("notifications")
SIGNAL_DEAD = ("INVALIDATED", "EXPIRED")


def utcnow() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


class DeliveryWorker:
    def __init__(self, state: StateManager, client: TelegramClient, cfg: LiveConfig, clock=utcnow):
        self.s, self.client, self.cfg, self.clock = state, client, cfg, clock

    # ---- startup recovery
    def recover(self) -> dict:
        """Re-queue ambiguous SENDING rows, then EXPIRE anything that must not be delivered late (old or no longer valid)."""
        now = self.clock()
        n_rec = self.s.recover_sending(now)
        expired = 0
        for n in self.s.pending_notifications():
            if self._ineligible(n, now):
                expired += 1
        return {"recovered": n_rec, "expired_on_recovery": expired}

    def _ineligible(self, n: dict, now) -> bool:
        """Mark and return True if the notification must not be sent now."""
        age_min = (now - pd.Timestamp(n["created_at"])).total_seconds() / 60
        if n["expires_at"] and now > pd.Timestamp(n["expires_at"]):
            self.s.mark_notif(n["notif_id"], now, "EXPIRED", "validity_window_ended_before_delivery"); self._sig(n, "EXPIRED_NOTIF"); return True
        if n["kind"] == "signal":
            sig = self.s.get_signal(n["signal_id"])
            if sig and sig["status"] in SIGNAL_DEAD:
                self.s.mark_notif(n["notif_id"], now, "INVALIDATED" if sig["status"] == "INVALIDATED" else "EXPIRED", f"signal_{sig['status'].lower()}_before_delivery")
                return True
        if n["last_error"] == "recovered_after_restart" and age_min > self.cfg.telegram_recovery_max_age_minutes:
            self.s.mark_notif(n["notif_id"], now, "EXPIRED", "stale_after_restart"); self._sig(n, "EXPIRED_NOTIF"); return True
        return False

    def _sig(self, n, _):
        if n["kind"] == "signal" and n["signal_id"]:
            sig = self.s.get_signal(n["signal_id"])
            if sig and sig["status"] in ("GENERATED", "QUEUED", "SENDING"):
                self.s.set_signal_status(n["signal_id"], "EXPIRED", "expired_before_delivery")

    # ---- one pass
    async def process_once(self) -> int:
        now = self.clock()
        sent = 0
        for n in self.s.claim_due(now):
            if self._ineligible(n, now):
                continue
            if n["kind"] == "signal":
                self.s.set_signal_status(n["signal_id"], "SENDING")
            res = await self.client.send(n["text"])
            now = self.clock()
            if res.ok:
                self.s.mark_delivered(n["notif_id"], now, res.message_id); sent += 1
                if n["kind"] == "signal":
                    sig = self.s.get_signal(n["signal_id"])
                    if sig and sig["status"] in ("GENERATED", "QUEUED", "SENDING"):
                        self.s.set_signal_status(n["signal_id"], "DELIVERED")
                log.info("telegram delivered notif=%s kind=%s msg_id=%s", n["notif_id"], n["kind"], res.message_id)
                continue
            log.warning("telegram failure notif=%s attempt=%s retryable=%s err=%s", n["notif_id"], n["attempts"], res.retryable, res.error)
            if res.retryable and n["attempts"] < self.cfg.telegram_retry_attempts:
                delay = res.retry_after if res.retry_after else min(self.cfg.telegram_backoff_base_seconds * 2 ** (n["attempts"] - 1),
                                                                   self.cfg.telegram_backoff_max_seconds)
                self.s.requeue(n["notif_id"], now, now + pd.Timedelta(seconds=delay), res.error)
                if n["kind"] == "signal":
                    self.s.set_signal_status(n["signal_id"], "QUEUED")
            else:
                self.s.mark_failed(n["notif_id"], now, res.error)
                if n["kind"] == "signal":
                    self.s.set_signal_status(n["signal_id"], "FAILED", f"telegram_delivery_failed:{res.error}")
                self.s.audit(now, "NOTIFICATION_FAILED", {"notif_id": n["notif_id"], "error": res.error, "attempts": n["attempts"]})
        return sent

    async def run(self, stop: asyncio.Event, poll_seconds: float = 1.0):
        while not stop.is_set():
            try:
                await self.process_once()
            except Exception:                                    # the worker must never die
                log.exception("delivery worker error")
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass
