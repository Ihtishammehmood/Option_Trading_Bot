"""Interactive Brokers adapter (ib_async). MARKET DATA ONLY: this module contains no order functionality by design
(tests assert that no order-placement/cancel/modify call exists anywhere in src/)."""
from __future__ import annotations
import asyncio
import json
import logging
import pandas as pd
from src.core.config import IBKRConfig
from src.providers.base import EntitlementError, MarketDataProvider, Observation, ProviderError, ProviderUnavailable, utcnow

log = logging.getLogger("app")
DATA_ERRORS = {354: "no market data subscription", 10089: "additional subscription required", 10167: "delayed data only",
               162: "historical data farm issue / pacing", 200: "no security definition", 2104: "farm ok", 2106: "hmds ok", 2158: "sec-def ok",
               10276: "news/WSH feed not allowed"}


class IBKRProvider(MarketDataProvider):
    name = "ibkr"

    def __init__(self, cfg: IBKRConfig, ib=None):
        self.cfg = cfg
        self.ib = ib
        self._contracts: dict = {}
        self._mult: dict[str, int] = {}
        self._subs: dict[str, object] = {}
        self._wsh_ready = False
        self._connected = False
        self.errors: list[tuple] = []

    async def connect(self):
        if self.ib is None:
            from ib_async import IB                               # lazy: not needed to run tests
            self.ib = IB()
        try:
            await self.ib.connectAsync(self.cfg.host, self.cfg.port, clientId=self.cfg.client_id, timeout=self.cfg.connect_timeout_seconds,
                                       readonly=True)               # readonly: the API connection cannot send orders
        except Exception as e:
            raise ProviderUnavailable(f"ibkr connect failed ({self.cfg.host}:{self.cfg.port} clientId={self.cfg.client_id}): {e}")
        self.ib.reqMarketDataType(self.cfg.market_data_type)
        self.ib.errorEvent += self._on_error
        self.ib.disconnectedEvent += lambda: setattr(self, "_connected", False)
        self._connected = True
        self._contracts.clear(); self._subs.clear(); self._wsh_ready = False   # contracts/subscriptions must be re-created after reconnect

    def _on_error(self, reqId, code, msg, *_):
        self.errors.append((reqId, code, msg)); self.errors = self.errors[-50:]
        if code in DATA_ERRORS and code not in (2104, 2106, 2158):
            log.warning("IBKR %s: %s (%s)", code, msg, DATA_ERRORS[code])

    async def disconnect(self):
        for bars in list(self._subs.values()):
            try: self.ib.cancelHistoricalData(bars)
            except Exception: pass
        self._subs.clear()
        if self.ib and self.ib.isConnected():
            self.ib.disconnect()
        self._connected = False

    async def healthy(self) -> bool:
        return bool(self.ib and self.ib.isConnected())

    async def _require_connected(self):
        if not await self.healthy():
            raise ProviderUnavailable("ibkr not connected")

    async def _qualify(self, symbol: str):
        if symbol in self._contracts:
            return self._contracts[symbol]
        await self._require_connected()
        from ib_async import Index, Stock
        c = Index("SPX", "CBOE", "USD") if symbol == "SPX" else Stock(symbol, "SMART", "USD")
        try:
            res = await self.ib.qualifyContractsAsync(c)
        except Exception as e:
            raise ProviderUnavailable(f"ibkr contract qualification failed for {symbol}: {e}")
        if not res or not getattr(res[0], "conId", 0):
            raise ProviderError(f"ibkr: could not qualify contract for {symbol}")
        self._contracts[symbol] = res[0]
        return res[0]

    @staticmethod
    def bars_to_frame(bars) -> pd.DataFrame:
        df = pd.DataFrame([{"date": b.date, "open": b.open, "high": b.high, "low": b.low, "close": b.close, "volume": max(float(b.volume), 0.0)} for b in bars])
        if df.empty:
            return df
        ts = pd.to_datetime(df["date"], utc=True)                        # formatDate=2 -> unambiguous UTC
        df["bar_start"] = ts.dt.tz_convert("America/New_York").dt.tz_localize(None)
        return df.drop(columns=["date"])

    async def get_underlying_bars(self, symbol: str, lookback_minutes: int) -> pd.DataFrame:
        """1-minute RTH TRADES bars labelled by bar START (ET naive). Includes the still-forming bar; callers drop bars whose end is
        in the future. With stream_bars=True a keepUpToDate subscription is opened ONCE per symbol (2 sessions of history) and kept
        current by IBKR, so steady-state cycles make no historical requests (no pacing problem)."""
        await self._require_connected()
        c = await self._qualify(symbol)
        streamable = self.cfg.stream_bars and lookback_minutes <= 2 * 390
        try:
            if streamable:
                bars = self._subs.get(symbol)
                if bars is None:
                    bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="2 D", barSizeSetting="1 min", whatToShow="TRADES",
                                                                useRTH=True, formatDate=2, keepUpToDate=True)
                    self._subs[symbol] = bars
            else:
                secs = max(60, int(lookback_minutes) * 60)
                dur = f"{secs} S" if secs <= 86400 else f"{-(-secs // 86400)} D"
                bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr=dur, barSizeSetting="1 min", whatToShow="TRADES",
                                                            useRTH=True, formatDate=2, keepUpToDate=False)
        except Exception as e:
            raise ProviderUnavailable(f"ibkr historical request failed for {symbol}: {e}")
        if not bars:
            codes = [x for x in self.errors if x[1] in (354, 10089, 162)]
            if codes:
                raise EntitlementError(f"ibkr no data for {symbol}: {codes[-1]}")
            return pd.DataFrame()
        df = self.bars_to_frame(bars)
        if streamable and len(df):
            df = df[df["bar_start"] >= df["bar_start"].iloc[-1] - pd.Timedelta(minutes=max(lookback_minutes, 1))]
        df["provider"], df["receipt_timestamp"] = self.name, utcnow()
        return df

    async def get_account_snapshot(self) -> dict:
        """READ-ONLY account view: NetLiquidation and open OPTION positions (nothing here can trade)."""
        await self._require_connected()
        accts = list(self.ib.managedAccounts())
        acct = self.cfg.account or (accts[0] if accts else "")
        try:
            vals = await asyncio.wait_for(self.ib.accountSummaryAsync(acct), timeout=15)
        except Exception as e:
            raise ProviderUnavailable(f"ibkr account summary failed: {e}")
        net = None
        for v in vals:
            if v.tag == "NetLiquidation" and v.currency in ("USD", "BASE", ""):
                net = float(v.value)
        pos = []
        for p in self.ib.positions(acct):
            c = p.contract
            if getattr(c, "secType", "") != "OPT" or not p.position:
                continue
            mult = int(float(c.multiplier or 100))
            exp = pd.Timestamp(str(c.lastTradeDateOrContractMonth)[:8])
            right = "CALL" if str(c.right).upper().startswith("C") else "PUT"
            pos.append(dict(symbol=c.symbol, expiration=exp, strike=float(c.strike), option_type=right, qty=float(p.position), multiplier=mult,
                            avg_price=float(p.avgCost) / mult if mult else None,
                            contract_id=f"{c.symbol}{exp:%y%m%d}{'C' if right == 'CALL' else 'P'}{int(round(float(c.strike) * 1000)):08d}"))
        return {"account": acct, "net_liquidation": net, "positions": pos, "timestamp": utcnow()}

    async def get_earnings_dates(self, symbol: str, days_ahead: int = 3) -> list | None:
        """Upcoming earnings dates via IBKR Wall Street Horizon (needs the WSH subscription). None = source unavailable
        (never an empty list for 'unknown'), [] = source works and no earnings in the window."""
        await self._require_connected()
        from ib_async import WshEventData
        from src.live.events import extract_earnings_dates
        c = await self._qualify(symbol)
        err_idx = len(self.errors)
        try:
            if not self._wsh_ready:
                meta = await asyncio.wait_for(self.ib.getWshMetaDataAsync(), timeout=15)
                new_errs = [x for x in self.errors[err_idx:] if x[1] in (10276, 354, 10089)]
                if new_errs or not meta:
                    raise EntitlementError(f"ibkr WSH metadata unavailable: {new_errs[-1] if new_errs else 'empty response'}")
                self._wsh_ready = True
            today = pd.Timestamp(utcnow()).tz_convert("America/New_York")
            data = WshEventData(conId=c.conId, filter=json.dumps({"wshe_ed": "true"}), startDate=today.strftime("%Y%m%d"),
                                endDate=(today + pd.Timedelta(days=days_ahead)).strftime("%Y%m%d"), totalLimit=20)
            raw = await asyncio.wait_for(self.ib.getWshEventDataAsync(data), timeout=15)
        except EntitlementError:
            raise
        except Exception as e:
            raise EntitlementError(f"ibkr WSH events unavailable for {symbol}: {type(e).__name__}: {e}")
        new_errs = [x for x in self.errors[err_idx:] if x[1] in (10276, 354, 10089)]
        if new_errs or not raw:
            raise EntitlementError(f"ibkr WSH events unavailable for {symbol}: {new_errs[-1] if new_errs else 'empty response'}")
        return extract_earnings_dates(raw)

    async def get_underlying_last(self, symbol: str) -> Observation:
        await self._require_connected()
        c = await self._qualify(symbol)
        try:
            t = (await self.ib.reqTickersAsync(c))[0]
        except Exception as e:
            raise ProviderUnavailable(f"ibkr ticker request failed for {symbol}: {e}")
        last = t.last if t.last == t.last and t.last else None
        mid = (t.bid + t.ask) / 2 if t.bid and t.ask and t.bid > 0 and t.ask > 0 else None
        price = last or mid
        ts = pd.Timestamp(t.time).tz_convert("UTC") if getattr(t, "time", None) is not None else None
        status = "OK" if price and ts is not None else "NO_PRICE_OR_TIMESTAMP"
        return Observation(self.name, symbol, None, ts, utcnow(), ts, float(price) if price else None, status)

    async def get_option_multiplier(self, symbol: str, contract: dict) -> int | None:
        """Read the real multiplier from IBKR contract details (never assumed)."""
        if symbol in self._mult:
            return self._mult[symbol]
        await self._require_connected()
        from ib_async import Option
        exp = pd.Timestamp(contract["expiration"]).strftime("%Y%m%d")
        o = Option(symbol, exp, float(contract["strike"]), "C" if contract["option_type"] == "CALL" else "P", "SMART")
        try:
            det = await self.ib.reqContractDetailsAsync(o)
        except Exception as e:
            raise ProviderUnavailable(f"ibkr contract details failed: {e}")
        if not det:
            return None
        m = int(float(det[0].contract.multiplier)); self._mult[symbol] = m
        return m
