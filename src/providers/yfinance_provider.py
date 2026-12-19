"""yfinance: SUPPLEMENTARY data only (daily OHLCV, warm-up history, cross-checks). Never a live/execution feed and never a silent
replacement for missing IBKR/ThetaData quotes - live methods raise NotSupported."""
from __future__ import annotations
import asyncio
import pandas as pd
from src.providers.base import MarketDataProvider, NotSupported, ProviderUnavailable, utcnow

YF_SYMBOL = {"SPX": "^GSPC"}


class YFinanceProvider(MarketDataProvider):
    name = "yfinance"

    async def connect(self): return None
    async def disconnect(self): return None
    async def healthy(self) -> bool: return True

    async def get_underlying_last(self, symbol):
        raise NotSupported("yfinance is not an execution-grade real-time feed")

    async def get_option_chain(self, symbol):
        raise NotSupported("yfinance option data is never used for signals")

    async def get_underlying_bars(self, symbol: str, lookback_minutes: int):
        raise NotSupported("use get_warmup_bars_1m (warm-up only)")

    def _history(self, symbol: str, **kw) -> pd.DataFrame:
        import yfinance as yf
        return yf.Ticker(YF_SYMBOL.get(symbol, symbol)).history(**kw)

    async def get_daily_bars(self, symbol: str, days: int = 120) -> pd.DataFrame:
        try:
            h = await asyncio.to_thread(self._history, symbol, period=f"{max(days, 5)}d", interval="1d", auto_adjust=False)
        except Exception as e:
            raise ProviderUnavailable(f"yfinance daily failed for {symbol}: {e}")
        if h.empty:
            return pd.DataFrame()
        h = h.reset_index()
        d = pd.to_datetime(h["Date"]).dt.tz_localize(None).dt.normalize()
        return pd.DataFrame({"date": d, "open": h["Open"], "high": h["High"], "low": h["Low"], "close": h["Close"], "volume": h["Volume"]})

    async def get_warmup_bars_1m(self, symbol: str, days: int = 7) -> pd.DataFrame:
        """Last <=7 days of 1m bars (yfinance limit) for GAP-FILLING history only. Labelled by bar start, ET naive, RTH only."""
        try:
            h = await asyncio.to_thread(self._history, symbol, period=f"{min(days, 7)}d", interval="1m", auto_adjust=False, prepost=False)
        except Exception as e:
            raise ProviderUnavailable(f"yfinance 1m failed for {symbol}: {e}")
        if h.empty:
            return pd.DataFrame()
        h = h.reset_index()
        ts = pd.to_datetime(h.iloc[:, 0])
        ts = ts.dt.tz_convert("America/New_York").dt.tz_localize(None) if ts.dt.tz is not None else ts
        df = pd.DataFrame({"bar_start": ts, "open": h["Open"], "high": h["High"], "low": h["Low"], "close": h["Close"], "volume": h["Volume"].astype(float)})
        df["provider"], df["receipt_timestamp"] = self.name, utcnow()
        return df
