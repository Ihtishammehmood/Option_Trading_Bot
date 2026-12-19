"""Policy layer: what gets enqueued (toggles), idempotency keys, infra-event aggregation/cooldown, message splitting."""
from __future__ import annotations
import pandas as pd
from src.core.config import LiveConfig
from src.live.state_manager import StateManager
from src.notifications import message_templates as mt


class NotificationManager:
    def __init__(self, state: StateManager, cfg: LiveConfig, templates: dict | None = None):
        self.s, self.cfg = state, cfg
        self.t = templates or mt.load_templates(cfg.message_template_path)

    def _enqueue(self, key, kind, text, now, signal_id=None, expires_at=None) -> list[int]:
        if not self.cfg.telegram_enabled:
            self.s.audit(now, "TELEGRAM_DISABLED_NOT_QUEUED", {"key": key}); return []
        ids = []
        parts = mt.split_message(text)
        for i, p in enumerate(parts):
            k = key if len(parts) == 1 else f"{key}#{i + 1}"
            nid = self.s.enqueue_notification(k, kind, p, now, signal_id, expires_at)
            if nid: ids.append(nid)
        return ids

    # ---- signals
    def notify_signal(self, payload: dict, now, expires_at) -> list[int]:
        if not (self.cfg.notifications.approved_signal and self.cfg.automatic_signal_delivery):
            return []
        text = mt.render(self.t["signal"], mt.signal_context(payload))
        return self._enqueue(f"signal:{payload['signal_id']}", "signal", text, now, payload["signal_id"], expires_at)

    def notify_invalidated(self, sig: dict, reason: str, now) -> list[int]:
        if not self.cfg.notifications.signal_invalidated: return []
        p = sig["payload"]
        text = mt.render(self.t["invalidated"], dict(signal_id=sig["signal_id"], symbol=sig["symbol"], signal_type=sig["signal_type"],
                                                    contract_id=sig["contract_id"], reason=reason, ts=str(now)))
        return self._enqueue(f"invalid:{sig['signal_id']}", "invalidated", text, now, sig["signal_id"])

    def notify_expired(self, sig: dict, now) -> list[int]:
        if not self.cfg.notifications.signal_expired: return []
        text = mt.render(self.t["expired"], dict(signal_id=sig["signal_id"], symbol=sig["symbol"], signal_type=sig["signal_type"],
                                                contract_id=sig["contract_id"], ts=str(now)))
        return self._enqueue(f"expired:{sig['signal_id']}", "expired", text, now, sig["signal_id"])

    def notify_level(self, sig: dict, event: str, detail: str, now) -> list[int]:
        if not self.cfg.notifications.level_events: return []
        text = mt.render(self.t["level_event"], dict(signal_id=sig["signal_id"], symbol=sig["symbol"], signal_type=sig["signal_type"],
                                                    contract_id=sig["contract_id"], event=event, detail=detail, ts=str(now)))
        return self._enqueue(f"level:{sig['signal_id']}:{event}", "level_event", text, now, sig["signal_id"])

    # ---- infrastructure (aggregated: one per kind+detail per cooldown window)
    def notify_system(self, kind: str, title: str, body: str, now, detail_key: str = "", icon: str = "ℹ️") -> list[int]:
        toggle = {"startup": "startup", "shutdown": "shutdown", "risk_lockout": "risk_lockout", "provider_disconnected": "provider_disconnected",
                  "data_stale": "data_stale", "daily_summary": "daily_summary", "rejected_opportunity": "rejected_opportunity"}.get(kind)
        if toggle and not getattr(self.cfg.notifications, toggle): return []
        window = max(self.cfg.infra_event_cooldown_minutes, 1)
        bucket = int(pd.Timestamp(now).timestamp() // (window * 60)) if kind not in ("startup", "shutdown") else int(pd.Timestamp(now).timestamp())
        text = mt.render(self.t["system"], dict(icon=icon, title=title, body=body, ts=str(now)))
        return self._enqueue(f"infra:{kind}:{detail_key}:{bucket}", kind, text, now)
