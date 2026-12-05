"""Make `bot/` importable in tests without importing `settings`.

`bot/settings.py` creates folders under `bot/` at import time, so the tests stub it out, exactly as the offline
replay harness does. Nothing here touches the live database, Telegram, IBKR or ThetaData: every test builds its
own fake store and sink.
"""

import os
import sys
import types
from datetime import datetime, timezone, timedelta

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BOT not in sys.path:
    sys.path.insert(0, BOT)

ET = timezone(timedelta(hours=-4), "ET")


def _stub_settings():
    if "settings" in sys.modules:
        return
    m = types.ModuleType("settings")
    m.ET = ET
    m.BASE = BOT
    # paths only, never written to: no test runs the recorder, the store or the outbox
    for name in ("REPORTS_DIR", "DATA_DIR", "LOG_DIR", "OUTBOX_DIR", "TEMPLATE_DIR"):
        setattr(m, name, os.path.join(BOT, name.split("_")[0].lower()))
    m.TEMPLATE_DIR = os.path.join(BOT, "alerts", "templates")
    m.DB_FILE = os.path.join(BOT, "data", "bot.db")
    m.EVENTS_FILE = os.path.join(BOT, "config", "events.json")
    m.KILL_FILE = os.path.join(BOT, "data", "kill")

    class ConfigError(Exception):
        pass

    m.ConfigError = ConfigError
    m.Config = object
    m.now_et = lambda: datetime(2026, 10, 22, 10, 0, tzinfo=ET)
    m.resolve_path = lambda p, *a, **k: p
    m.setup_logging = lambda *a, **k: None
    sys.modules["settings"] = m


def _stub_clock():
    """`core.market_calendar` pulls settings; the tests drive time themselves."""
    if "core.market_calendar" in sys.modules:
        return
    import core  # noqa: F401  (the real package, so `core.bars` still imports normally)

    m = types.ModuleType("core.market_calendar")

    class _Clock:
        def __init__(self):
            self._now = datetime(2026, 10, 22, 10, 0, tzinfo=ET)

        def set(self, when):
            self._now = when

        def now(self):
            return self._now

    m.CLOCK = _Clock()
    sys.modules["core.market_calendar"] = m


def _stub_third_party():
    """Dummy modules for the presentation and transport libraries the bot imports at module level.

    `signals/pipeline.py` pulls the card renderer, Telegram and IBKR through its imports, none of which a unit
    test of a pure method needs. Installing them would make the test suite depend on the whole runtime stack;
    stubbing them keeps it to pandas and the standard library. Each stub raises if anything actually CALLS it,
    so a test can never quietly exercise a fake transport.
    """
    class _Boom:
        def __init__(self, name):
            self._name = name

        def __call__(self, *a, **k):
            raise RuntimeError("the tests must not use %s" % self._name)

        def __getattr__(self, item):
            return _Boom("%s.%s" % (self._name, item))

    for name in ("arabic_reshaper", "bidi", "bidi.algorithm", "telegram", "telegram.constants",
                 "telegram.error", "telegram.request", "ib_async", "ib_async.util", "matplotlib",
                 "matplotlib.pyplot", "matplotlib.figure", "numba"):
        if name in sys.modules:
            continue
        mod = types.ModuleType(name)
        mod.__path__ = []
        mod.__getattr__ = lambda item, _n=name: _Boom("%s.%s" % (_n, item))
        sys.modules[name] = mod


_stub_settings()
_stub_clock()
_stub_third_party()
