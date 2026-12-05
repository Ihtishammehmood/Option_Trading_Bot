"""Telegram output. In dry_run mode (until the bots and channels exist) every message is written to the outbox
folder (PNG, text and JSON) with a local message id, so reply chains and follow-ups can be checked end to end.
In live_send mode it posts with python-telegram-bot (token from .env TELEGRAM_BOT_TOKEN), respecting a minimum
interval per chat and waiting out Telegram flood control (429). Channels: companies, indexes, general (daily
summary) and admin (private health messages); in live_send a channel with no chat id still goes to the outbox."""

import asyncio
import html
import json
import logging
import os
import re
import time

from core.market_calendar import CLOCK
from settings import OUTBOX_DIR

logger = logging.getLogger("telegram_out")


def _visible_len(text):
    """Length Telegram counts for a caption: HTML tags removed, entities decoded, in UTF-16 code units."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


class TelegramOut:
    def __init__(self, cfg, store):
        self.store = store
        self.dry_run = cfg.str("general", "run_mode") != "live_send"
        self.chats = {name: cfg.str("telegram", "%s_chat_id" % name)
                      for name in ("companies", "indexes", "general", "admin", "forward_test")}
        self.min_interval = cfg.float("telegram", "min_interval_s")
        self._last_sent = {}
        self._lock = asyncio.Lock()
        self.bot = None
        if not self.dry_run:
            token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
            # the alert channels are required; general (Bader posts there himself), admin and
            # forward_test may stay empty - an empty forward_test means shadow alerts go to the outbox, which
            # is the safe default while a strategy is being forward-tested
            missing = [n for n in ("companies", "indexes") if not self.chats[n]]
            if not token or missing:
                raise ValueError("live_send needs TELEGRAM_BOT_TOKEN in .env and chat ids for: %s" % ", ".join(missing))
            from telegram import Bot
            from telegram.request import HTTPXRequest
            # a card upload can take longer than the library's 5 s default, and a timed-out send may still be
            # posted (an untracked duplicate), so the timeouts are generous
            self.bot = Bot(token, request=HTTPXRequest(connect_timeout=10.0, read_timeout=30.0,
                                                       write_timeout=30.0, pool_timeout=10.0))
        self._counter = int(self.store.kv_get("outbox_counter", 0))
        logger.info("Telegram output: %s", "DRY RUN (outbox folder)" if self.dry_run else "LIVE to %s, outbox for %s" % (
            ", ".join(n for n, v in self.chats.items() if v), ", ".join(n for n, v in self.chats.items() if not v) or "none"))

    async def _pace(self, chat):
        last = self._last_sent.get(chat, 0.0)
        wait = self.min_interval - (time.time() - last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_sent[chat] = time.time()

    async def _api(self, method, **kwargs):
        """One Bot API call; on flood control (429) waits the time Telegram asks for, then tries again."""
        from telegram.error import RetryAfter
        for attempt in range(3):
            try:
                return await method(**kwargs)
            except RetryAfter as exc:
                wait = exc.retry_after
                wait = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                logger.warning("Telegram flood control: waiting %.0f s (attempt %d)", wait, attempt + 1)
                await asyncio.sleep(wait + 1)
        return await method(**kwargs)

    def _outbox(self, channel, kind, signal_id, text, photo, reply_to):
        self._counter += 1
        self.store.kv_set("outbox_counter", self._counter)
        stamp = CLOCK.now().strftime("%Y%m%d_%H%M%S")
        base = os.path.join(OUTBOX_DIR, "%s_%04d_%s_%s_%s" % (stamp, self._counter, channel, kind,
                                                               (signal_id or "none").replace("|", "-")))
        if photo is not None:
            with open(base + ".png", "wb") as handle:
                handle.write(photo)
        with open(base + ".txt", "w", encoding="utf-8") as handle:
            handle.write(text)
        with open(base + ".json", "w", encoding="utf-8") as handle:
            json.dump({"channel": channel, "kind": kind, "signal_id": signal_id, "message_id": self._counter,
                       "reply_to": reply_to, "photo": photo is not None}, handle, ensure_ascii=False, indent=1)
        return str(self._counter), base

    async def send(self, channel, kind, text, signal_id=None, photo=None, reply_to=None):
        """Returns the message id (string)."""
        async with self._lock:
            if self.dry_run or not self.chats.get(channel):
                message_id, path = self._outbox(channel, kind, signal_id, text, photo, reply_to)
                self.store.add_message(signal_id, kind, channel, self.chats.get(channel) or channel, message_id,
                                       reply_to, True, path)
                logger.info("[outbox] %s %s %s -> message %s%s", channel, kind, signal_id or "", message_id,
                            (" (reply to %s)" % reply_to) if reply_to else "")
                return message_id
            chat = self.chats[channel]
            await self._pace(chat)
            try:
                if photo is not None:
                    # Telegram caps a photo caption at 1024 characters; a longer text follows as a reply to the card
                    fits = _visible_len(text) <= 1024
                    msg = await self._api(self.bot.send_photo, chat_id=chat, photo=photo,
                                          caption=text if fits else None, parse_mode="HTML",
                                          reply_to_message_id=int(reply_to) if reply_to else None,
                                          allow_sending_without_reply=True)
                    if not fits:
                        await self._pace(chat)
                        try:
                            await self._api(self.bot.send_message, chat_id=chat, text=text[:4096], parse_mode="HTML",
                                              reply_to_message_id=msg.message_id,
                                              disable_web_page_preview=True)
                        except Exception as exc:  # the card is out, so its id still anchors the follow-ups
                            logger.error("Telegram caption text to %s failed: %s", channel, exc)
                else:
                    msg = await self._api(self.bot.send_message, chat_id=chat, text=text[:4096], parse_mode="HTML",
                                            reply_to_message_id=int(reply_to) if reply_to else None,
                                            allow_sending_without_reply=True,
                                            disable_web_page_preview=True)
            except Exception as exc:  # telegram raises many error types (network, flood control, bad request)
                logger.error("Telegram send to %s failed: %s", channel, exc)
                return None
            self.store.add_message(signal_id, kind, channel, chat, msg.message_id, reply_to, False, None)
            return str(msg.message_id)

    async def admin(self, text):
        """Free text for the admin chat (escaped, because messages are sent as HTML)."""
        return await self.send("admin", "admin", html.escape(str(text)))
