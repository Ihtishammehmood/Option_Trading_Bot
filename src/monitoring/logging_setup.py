"""Structured, rotating, secret-redacting logs: app, data_quality, strategy, notifications (+console)."""
from __future__ import annotations
import json
import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
SECRET_ENV = ("TELEGRAM_BOT_TOKEN", "THETADATA_PASSWORD", "THETADATA_USERNAME")


class RedactFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        for k in SECRET_ENV:
            v = os.environ.get(k)
            if v and len(v) > 3:
                msg = msg.replace(v, "<redacted>")
        record.msg, record.args = TOKEN_RE.sub("<redacted-token>", msg), ()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, r):
        d = {"ts": self.formatTime(r, "%Y-%m-%dT%H:%M:%S"), "level": r.levelname, "logger": r.name, "msg": r.getMessage()}
        if r.exc_info:
            d["exc"] = self.formatException(r.exc_info)
        return json.dumps(d, default=str)


def setup_logging(log_dir: str = "outputs/logs", level: str = "INFO", console: bool = True):
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    red = RedactFilter()
    for name in ("app", "data_quality", "strategy", "notifications"):
        lg = logging.getLogger(name)
        lg.setLevel(level); lg.propagate = False
        for h in list(lg.handlers):
            lg.removeHandler(h)
        fh = RotatingFileHandler(Path(log_dir) / f"{name}.log", maxBytes=10_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(JsonFormatter()); fh.addFilter(red); lg.addHandler(fh)
        if console:
            ch = logging.StreamHandler(); ch.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")); ch.addFilter(red); lg.addHandler(ch)
