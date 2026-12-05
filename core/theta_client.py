"""Async REST client for the Theta Terminal v3 (adapted from data_research/theta_common.py).

Changes for production: per-call timeouts, retries with backoff on connection errors, 429, 474 (DISCONNECTED) and
571 (SERVER_STARTING), one shared history semaphore (the Options Standard plan allows 4 concurrent history requests)
and a separate semaphore for snapshots (snapshots are exempt from the 4-request limit)."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from settings import ET

logger = logging.getLogger("theta")

THETA_ERROR_CODES = {
    200: "OK", 403: "PERMISSION_403", 404: "NO_IMPL", 429: "OS_LIMIT", 470: "GENERAL", 471: "PERMISSION",
    472: "NO_DATA", 473: "INVALID_PARAMS", 474: "DISCONNECTED", 475: "TERMINAL_PARSE", 476: "WRONG_IP",
    477: "NO_PAGE_FOUND", 478: "INVALID_SESSION_ID", 571: "SERVER_STARTING", 572: "UNCAUGHT_ERROR",
}
RETRY_STATUSES = (-1, 429, 474, 503, 571, 572)


@dataclass
class ThetaResult:
    endpoint: str
    params: dict
    status: int
    error_name: str
    latency_s: float
    rows: list = field(default_factory=list)
    error_text: str = ""
    retries: int = 0

    @property
    def ok(self):
        return self.status == 200

    @property
    def no_data(self):
        return self.status == 472


class ThetaClient:
    def __init__(self, cfg):
        host = cfg.str("theta", "host")
        port = cfg.int("theta", "port")
        self.base_url = "http://%s:%d/v3" % (host, port)
        self.client = httpx.AsyncClient(base_url=self.base_url, timeout=httpx.Timeout(300.0, connect=10.0))
        self.history_sem = asyncio.Semaphore(cfg.int("theta", "history_concurrency"))
        self.snapshot_sem = asyncio.Semaphore(cfg.int("theta", "snapshot_concurrency"))
        # every request (snapshot and history) also shares this limit, so the Terminal never gets more at once
        self.total_sem = asyncio.Semaphore(cfg.int("theta", "total_concurrency"))
        # end-of-day history (the background backfills) may hold at most half of the slots: on a slow line those
        # requests took minutes and the minute cycle waited behind them with no timeout (Oct 8)
        self.eod_sem = asyncio.Semaphore(max(1, cfg.int("theta", "total_concurrency") // 2))
        self.snapshot_timeout = cfg.float("theta", "snapshot_timeout_s")
        self.history_timeout = cfg.float("theta", "history_timeout_s")
        self.eod_timeout = cfg.float("theta", "eod_timeout_s")
        self.max_retries = cfg.int("theta", "max_retries")
        self.fail_streak = 0
        self.last_ok_ts = 0.0
        self.calls = 0
        self.failures = 0

    async def close(self):
        await self.client.aclose()

    async def ready(self):
        try:
            response = await asyncio.wait_for(self.client.get("/calendar/today", params={"format": "ndjson"}), 4)
            return response.status_code == 200
        except (httpx.HTTPError, asyncio.TimeoutError, OSError):
            return False

    async def snapshot(self, endpoint, params):
        async with self.snapshot_sem:
            return await self._get(endpoint, params, self.snapshot_timeout)

    async def history(self, endpoint, params, eod=False):
        if eod:
            async with self.eod_sem:
                async with self.history_sem:
                    return await self._get(endpoint, params, self.eod_timeout)
        async with self.history_sem:
            return await self._get(endpoint, params, self.history_timeout)

    async def _get(self, endpoint, params, timeout_s):
        query = dict(params)
        query["format"] = "ndjson"
        retries = 0
        t0 = time.perf_counter()
        while True:
            status = -1
            body = ""
            error_text = ""
            try:
                async with self.total_sem:
                    response = await asyncio.wait_for(self.client.get(endpoint, params=query), timeout_s)
                status = response.status_code
                body = response.text
            except asyncio.TimeoutError:
                error_text = "timeout after %.0f s" % timeout_s
            except (httpx.HTTPError, OSError) as exc:
                error_text = "%s: %s" % (type(exc).__name__, exc)
            if status in RETRY_STATUSES and retries < self.max_retries:
                retries += 1
                await asyncio.sleep(min(8.0, 0.5 * (2 ** (retries - 1))))
                continue
            break
        latency = time.perf_counter() - t0
        self.calls += 1
        rows = parse_ndjson(body) if status == 200 else []
        if status not in (200, -1):
            error_text = body.strip()[:300]
        if status in (200, 472):
            self.fail_streak = 0
            self.last_ok_ts = time.time()
        else:
            self.fail_streak += 1
            self.failures += 1
            logger.warning("Theta %s %s -> %s %s (%.1f s, %d retries)", endpoint, _short(params), status,
                           error_text[:160], latency, retries)
        name = THETA_ERROR_CODES.get(status, "CONNECTION_ERROR" if status == -1 else "HTTP_%d" % status)
        return ThetaResult(endpoint=endpoint, params=dict(params), status=status, error_name=name,
                           latency_s=latency, rows=rows, error_text=error_text, retries=retries)


def _short(params):
    return ",".join("%s=%s" % (k, v) for k, v in params.items() if k != "format")


def parse_ndjson(body):
    rows = []
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def parse_et_timestamp(value):
    """ThetaData timestamps carry no timezone; they are New York time."""
    if not value or not isinstance(value, str):
        return None
    text = value.replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=ET)
        except ValueError:
            continue
    return None


def normalize_expiration(value):
    text = str(value).strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text.replace("-", "")
    return text


def to_float(value):
    try:
        if value is None or value == "":
            return None
        number = float(value)
        if number != number:
            return None
        return number
    except (TypeError, ValueError):
        return None


def right_letter(value):
    text = str(value or "").strip().upper()
    return text[:1] if text else ""


def contract_key(root, expiration, strike, right):
    return "%s|%s|%.3f|%s" % (root, normalize_expiration(expiration), float(strike), right_letter(right))
