import asyncio
from datetime import datetime, timezone

import conftest  # noqa: F401
import pytest

import core.ib_data as ib_data
from core.ib_data import BLOCKED_CLIENT_METHODS, BLOCKED_IB_METHODS, IBData


class FakeClient:
    def __init__(self):
        for name in BLOCKED_CLIENT_METHODS:
            setattr(self, name, lambda *args, **kwargs: None)


class FakeIB:
    def __init__(self):
        for name in BLOCKED_IB_METHODS:
            setattr(self, name, lambda *args, **kwargs: None)
        self.client = FakeClient()
        self.reqMktData = lambda *args, **kwargs: "market-data"
        self.connection_args = None
        self.market_data_type = None

    async def connectAsync(self, *args, **kwargs):
        self.connection_args = (args, kwargs)

    def reqMarketDataType(self, market_data_type):
        self.market_data_type = market_data_type

    async def reqCurrentTimeAsync(self):
        return datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)


def test_order_and_account_methods_raise_on_ib_and_low_level_client():
    adapter = IBData.__new__(IBData)
    adapter.ib = FakeIB()

    adapter._block_order_methods()

    for name in BLOCKED_IB_METHODS:
        with pytest.raises(PermissionError, match="never trades"):
            getattr(adapter.ib, name)()
    for name in BLOCKED_CLIENT_METHODS:
        with pytest.raises(PermissionError, match="never trades"):
            getattr(adapter.ib.client, name)()
    assert adapter.ib.reqMktData() == "market-data"


def test_ib_connection_is_read_only_and_requests_no_startup_account_fields(monkeypatch):
    class Config:
        def float(self, section, key):
            assert (section, key) == ("ibkr", "max_clock_offset_s")
            return 5.0

    class Clock:
        def __init__(self):
            self.offset_args = None

        def set_offset(self, server_time, max_clock_offset):
            self.offset_args = (server_time, max_clock_offset)

    adapter = IBData.__new__(IBData)
    adapter.ib = FakeIB()
    adapter.host = "127.0.0.1"
    adapter.port = 7499
    adapter.client_ids = [71]
    adapter.connect_timeout = 10
    adapter.connected_client_id = None
    adapter.cfg = Config()
    clock = Clock()
    monkeypatch.setattr(ib_data, "CLOCK", clock)

    asyncio.run(adapter.connect())

    _args, kwargs = adapter.ib.connection_args
    assert kwargs["readonly"] is True
    assert kwargs["fetchFields"] == ib_data.StartupFetchNONE
    assert adapter.ib.market_data_type == 1
    assert adapter.connected_client_id == 71
    assert clock.offset_args[1] == 5.0
