"""Paths, configuration loader and logging for the Wall Street Options alert bot.

All paths are built from BASE_PATH (absolute, works when frozen into an exe).
All thresholds, weights and switches live in config/bot.cfg; nothing is hard coded in the modules.
"""

import configparser
import logging
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


def _resolve_base_path():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_PATH = _resolve_base_path()

CONFIG_DIR = os.path.join(BASE_PATH, "config")
CFG_FILE = os.path.join(CONFIG_DIR, "bot.cfg")
TEMPLATE_DIR = os.path.join(CONFIG_DIR, "templates")
EVENTS_FILE = os.path.join(CONFIG_DIR, "events.csv")
ASSETS_DIR = os.path.join(BASE_PATH, "assets")
FONTS_DIR = os.path.join(ASSETS_DIR, "fonts")
LOG_DIR = os.path.join(BASE_PATH, "logs")
DATA_DIR = os.path.join(BASE_PATH, "data")
DB_FILE = os.path.join(DATA_DIR, "bot.db")
OUTBOX_DIR = os.path.join(BASE_PATH, "outbox")
REPORTS_DIR = os.path.join(BASE_PATH, "reports")
ENV_FILE = os.path.join(BASE_PATH, ".env")
KILL_FILE = os.path.join(DATA_DIR, "KILL")

ET = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

load_dotenv(ENV_FILE)

for _folder in (LOG_DIR, DATA_DIR, OUTBOX_DIR, REPORTS_DIR):
    os.makedirs(_folder, exist_ok=True)


def resolve_path(path_text):
    """Relative paths in the cfg are relative to BASE_PATH."""
    if os.path.isabs(path_text):
        return os.path.abspath(path_text)
    return os.path.abspath(os.path.join(BASE_PATH, path_text))


def now_et():
    return datetime.now(ET)


class ConfigError(Exception):
    pass


class Config:
    """Typed access to bot.cfg. Every getter raises ConfigError on a missing or bad key, so a bad file stops the bot
    at startup instead of failing in the middle of a session."""

    def __init__(self, path=CFG_FILE):
        self.path = path
        self.parser = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
        self.parser.optionxform = str
        if not os.path.exists(path):
            raise ConfigError("Config file not found: %s" % path)
        with open(path, "r", encoding="utf-8") as handle:
            self.parser.read_file(handle)

    def _raw(self, section, key):
        if not self.parser.has_section(section):
            raise ConfigError("Missing section [%s] in %s" % (section, self.path))
        if not self.parser.has_option(section, key):
            raise ConfigError("Missing key '%s' in section [%s] of %s" % (key, section, self.path))
        return self.parser.get(section, key).strip()

    def has(self, section, key=None):
        if key is None:
            return self.parser.has_section(section)
        return self.parser.has_option(section, key)

    def str(self, section, key):
        return self._raw(section, key)

    def int(self, section, key):
        value = self._raw(section, key)
        try:
            return int(value)
        except ValueError:
            raise ConfigError("[%s] %s must be an integer, got '%s'" % (section, key, value))

    def float(self, section, key):
        value = self._raw(section, key)
        try:
            return float(value)
        except ValueError:
            raise ConfigError("[%s] %s must be a number, got '%s'" % (section, key, value))

    def bool(self, section, key):
        value = self._raw(section, key).lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        raise ConfigError("[%s] %s must be true or false, got '%s'" % (section, key, value))

    def list(self, section, key):
        value = self._raw(section, key)
        return [item.strip() for item in value.split(",") if item.strip()]

    def float_list(self, section, key):
        items = self.list(section, key)
        try:
            return [float(item) for item in items]
        except ValueError:
            raise ConfigError("[%s] %s must be a comma separated list of numbers" % (section, key))

    def section(self, section):
        if not self.parser.has_section(section):
            raise ConfigError("Missing section [%s] in %s" % (section, self.path))
        return {key: self.parser.get(section, key).strip() for key in self.parser.options(section)}

    def sections(self, prefix=""):
        return [name for name in self.parser.sections() if name.startswith(prefix)]


class _EtFormatter(logging.Formatter):
    """Every log line carries New York time, whatever the PC timezone is."""

    def formatTime(self, record, datefmt=None):
        moment = datetime.fromtimestamp(record.created, ET)
        return moment.strftime("%Y-%m-%d %H:%M:%S") + ".%03d ET" % record.msecs


def setup_logging(name, level=logging.INFO):
    stamp = now_et().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(LOG_DIR, "%s_%s.log" % (name, stamp))
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = _EtFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    root.addHandler(console_handler)
    logging.captureWarnings(True)
    for noisy in ("httpx", "httpcore", "websockets", "ib_async", "telegram", "PIL", "numba", "yfinance",
                  "peewee", "urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logger = logging.getLogger(name)
    local_now = datetime.now().astimezone()
    logger.info("Log file: %s", log_path)
    logger.info("Local time %s (UTC offset %s), New York time %s", local_now.strftime("%Y-%m-%d %H:%M:%S"),
                local_now.strftime("%z"), now_et().strftime("%Y-%m-%d %H:%M:%S"))
    return logger
