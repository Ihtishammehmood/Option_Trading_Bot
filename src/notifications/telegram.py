"""Telegram Bot API client (httpx). Distinguishes retryable from permanent failures; never logs the token."""
from __future__ import annotations
import os
from dataclasses import dataclass
import httpx


@dataclass
class DeliveryResult:
    ok: bool
    message_id: str | None = None
    retryable: bool = False
    retry_after: float | None = None
    error: str = ""


class TelegramClient:
    def __init__(self, token: str | None = None, chat_id: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 10.0, base_url: str = "https://api.telegram.org"):
        self.token = token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")
        self._client = httpx.AsyncClient(transport=transport, timeout=timeout)
        self.base_url = base_url

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _clean(self, s: str) -> str:
        return s.replace(self.token, "<token>") if self.token else s

    async def send(self, text: str, parse_mode: str | None = "HTML") -> DeliveryResult:
        if not self.configured:
            return DeliveryResult(False, retryable=False, error="telegram_not_configured (set TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        payload = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        try:
            r = await self._client.post(f"{self.base_url}/bot{self.token}/sendMessage", json=payload)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            return DeliveryResult(False, retryable=True, error=self._clean(f"network:{type(e).__name__}:{e}"))
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200 and body.get("ok"):
            return DeliveryResult(True, message_id=str(body["result"]["message_id"]))
        desc = self._clean(str(body.get("description", r.text[:200])))
        if r.status_code == 429:
            ra = body.get("parameters", {}).get("retry_after")
            return DeliveryResult(False, retryable=True, retry_after=float(ra) if ra else None, error=f"rate_limited:{desc}")
        if r.status_code >= 500:
            return DeliveryResult(False, retryable=True, error=f"telegram_{r.status_code}:{desc}")
        return DeliveryResult(False, retryable=False, error=f"telegram_{r.status_code}:{desc}")   # 400/401/403/404: retrying cannot help

    async def aclose(self):
        await self._client.aclose()
