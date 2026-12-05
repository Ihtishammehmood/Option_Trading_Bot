import asyncio
from datetime import datetime

import pandas as pd
import pytest

import conftest  # noqa: F401
from core.store import Store
from signals.state import SignalManager
from settings import ET


def test_store_migrates_v27_lifecycle_fields_and_persists_events(tmp_path):
    store = Store(str(tmp_path / "signals.db"))
    try:
        columns = {row["name"] for row in store.query("PRAGMA table_info(signals)")}
        assert {"tier", "premium_stop_pct", "close_reason", "exit_price", "expiry_bucket"} <= columns

        store.add_signal_event("signal-1", "T1_HIT", {"price": 2.5})
        event = store.query("SELECT event_type, details FROM signal_events WHERE signal_id='signal-1'")[0]
        assert event["event_type"] == "T1_HIT"
        assert '"price": 2.5' in event["details"]
    finally:
        store.close()


def test_active_signal_closes_at_1545_with_exact_reason_and_lifecycle_event():
    class FakeStore:
        def __init__(self):
            self.events = []
            self.states = []
            self.updates = []

        def execute(self, sql, params=()):
            self.updates.append((sql, params))

        def log_state(self, signal_id, old, new, note):
            self.states.append((signal_id, old, new, note))

        def add_signal_event(self, signal_id, event_type, details):
            self.events.append((signal_id, event_type, details))

    class EmptyBars:
        def get(self, symbol, timeframe):
            return pd.DataFrame(
                columns=["open", "high", "low", "close", "volume"],
                index=pd.DatetimeIndex([], tz=ET),
            )

    manager = SignalManager.__new__(SignalManager)
    manager.store = FakeStore()
    manager.bars = EmptyBars()
    manager.trigger_tf = "5m"
    manager.stop_tf = "15m"
    manager.zero_stop_tf = "5m"
    manager.v27_enabled = True
    manager._last_bid = {}
    manager._last_quote_ts = {}
    manager._stop_checked = {}
    messages = []

    async def follow(_signal, template, extra):
        messages.append((template, extra))

    manager._follow = follow
    now = datetime(2026, 12, 3, 15, 45, tzinfo=ET)
    signal = {
        "id": "signal-1", "symbol": "AAPL", "direction": "CALL", "created_ts": int(now.timestamp()) - 600,
        "state": "ACTIVE", "triggered_ts": int(now.timestamp()) - 300, "trigger_level": 100.0,
        "valid_until": int(now.timestamp()), "invalidation": 95.0, "target1": 105.0, "target2": 110.0,
        "time_stop_bars": 8, "t1_ts": None, "expiration": "20261203", "trade_type": "zero_dte",
        "opt_stop": 1.0, "opt_entry": 2.0, "opt_target1": 3.0, "opt_target2": 4.0,
        "option_mid_at_alert": 2.0,
    }

    asyncio.run(manager._advance(signal, now, int(now.timestamp()), quotes=False))

    assert signal["state"] == "CLOSED"
    assert signal["outcome"] == "EOD_CLOSE_1545_LE_7DTE"
    assert manager.store.events[0][1] == "EOD_CLOSE_1545_LE_7DTE"
    assert messages[0][0] == "followup_eod"


def test_tier_premium_stop_closes_from_the_option_bid_and_records_telemetry():
    class FakeStore:
        def __init__(self):
            self.events = []

        def execute(self, sql, params=()):
            pass

        def log_state(self, signal_id, old, new, note):
            pass

        def add_signal_event(self, signal_id, event_type, details):
            self.events.append((event_type, details))

    class Universe:
        @staticmethod
        def validate_alert_symbol(_symbol):
            return True, None

    manager = SignalManager.__new__(SignalManager)
    manager.store = FakeStore()
    manager.universe = Universe()
    manager.v27_enabled = True
    manager._last_quote_ts = {}
    manager._stop_checked = {}
    messages = []

    async def follow(_signal, template, extra):
        messages.append((template, extra))

    manager._follow = follow
    now = datetime(2026, 12, 3, 10, 0, tzinfo=ET)
    signal = {
        "id": "signal-2", "symbol": "AAPL", "direction": "CALL", "state": "ACTIVE", "t1_ts": None,
        "opt_entry": 2.0, "premium_stop_pct": 0.40, "opt_target1": 3.0, "opt_target2": 4.0,
        "option_mid_at_alert": 2.0, "trade_type": "swing", "trigger_level": 100.0,
        "invalidation": 95.0, "target1": 105.0, "target2": 110.0, "valid_until": 0,
        "created_ts": 0, "time_stop_bars": 8, "channel": "main", "message_id": "1",
        "opt_stop": 1.0, "expiry_bucket": "0DTE",
    }

    closed = asyncio.run(manager._contract_exits(
        signal, 1.15, 1.10,
        pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([], tz=ET)),
        "15m", now, now, int(now.timestamp()),
    ))

    assert closed
    assert signal["outcome"] == "PREMIUM_STOP"
    assert signal["alert_trigger_price"] == 1.2
    assert signal["subsequent_available_price"] == 1.10
    assert signal["price_diff_pct"] == pytest.approx((1.10 - 1.20) / 1.20 * 100)
    telemetry = next(details for event, details in manager.store.events if event == "STOP_TELEMETRY")
    assert telemetry["close_reason"] == "EARLY_0DTE_BID_STOP"
    assert any(event == "EARLY_0DTE_BID_STOP" for event, _details in manager.store.events)
    assert messages[0][0] == "followup_stop"
