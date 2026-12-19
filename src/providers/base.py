"""Provider abstractions + the provenance record every observation must carry."""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass
import pandas as pd


class ProviderError(Exception): ...
class ProviderUnavailable(ProviderError): """Connection / transport failure (retryable)."""
class EntitlementError(ProviderError): """Subscription does not cover the request - never papered over with other data."""
class NotSupported(ProviderError): """The provider is intentionally not used for this data type."""


@dataclass
class Observation:
    provider: str
    symbol: str
    contract_symbol: str | None
    event_timestamp: pd.Timestamp | None      # when the market event happened (UTC)
    receipt_timestamp: pd.Timestamp           # when we received it (UTC)
    source_timestamp: pd.Timestamp | None     # timestamp as stated by the provider (UTC)
    price: float | None
    data_quality_status: str = "OK"


class MarketDataProvider(ABC):
    name = "base"

    @abstractmethod
    async def connect(self) -> None: ...
    @abstractmethod
    async def disconnect(self) -> None: ...
    @abstractmethod
    async def healthy(self) -> bool: ...

    async def get_underlying_bars(self, symbol: str, lookback_minutes: int) -> pd.DataFrame: raise NotSupported(f"{self.name}: underlying bars")
    async def get_underlying_last(self, symbol: str) -> Observation: raise NotSupported(f"{self.name}: underlying last")
    async def get_option_chain(self, symbol: str) -> pd.DataFrame: raise NotSupported(f"{self.name}: option chain")
    async def get_option_multiplier(self, symbol: str, contract: dict) -> int | None: raise NotSupported(f"{self.name}: contract details")
    async def get_history_bars_1m(self, symbol: str, d0, d1) -> pd.DataFrame: raise NotSupported(f"{self.name}: 1m history")
    async def get_calendar_year(self, year: int) -> dict: raise NotSupported(f"{self.name}: calendar")
    async def get_open_today(self) -> bool | None: raise NotSupported(f"{self.name}: calendar")
    async def get_risk_free_rate(self) -> float | None: raise NotSupported(f"{self.name}: interest rate")
    async def get_dividends(self, symbol: str, start, end) -> pd.DataFrame: raise NotSupported(f"{self.name}: dividends")
    async def get_account_snapshot(self) -> dict: raise NotSupported(f"{self.name}: account")
    async def get_earnings_dates(self, symbol: str, days_ahead: int = 3): raise NotSupported(f"{self.name}: events")


def utcnow() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")
