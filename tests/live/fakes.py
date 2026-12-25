"""Fake providers for offline testing of the live system (no credentials, no network)."""
from __future__ import annotations
import numpy as np, pandas as pd
from src.options.greeks import bs_greeks, bs_price
from src.providers.base import MarketDataProvider, Observation, ProviderUnavailable


class World:
    """Shared simulated wall clock + data."""
    def __init__(self, bars: dict[str, pd.DataFrame], now: pd.Timestamp):
        self.bars, self.now = bars, now
    @property
    def now_et(self): return self.now.tz_convert("America/New_York").tz_localize(None)
    def clock(self): return self.now


class FakeIBKR(MarketDataProvider):
    name = "ibkr"
    def __init__(self, world: World): self.w, self.down, self.lag_minutes, self.calls, self.mult = world, False, 0, 0, 100
    async def connect(self):
        if self.down: raise ProviderUnavailable("fake ibkr down")
    async def disconnect(self): pass
    async def healthy(self): return not self.down
    async def get_underlying_bars(self, symbol, lookback_minutes):
        self.calls += 1
        if self.down: raise ProviderUnavailable("fake ibkr down")
        b = self.w.bars[symbol]; now = self.w.now_et - pd.Timedelta(minutes=self.lag_minutes)
        if lookback_minutes >= 390:       # real IBKR returns whole sessions for "N D" requests
            days = b[b.bar_start <= now].bar_start.dt.normalize().drop_duplicates().tail(max(int(round(lookback_minutes / 390)), 1))
            d = b[(b.bar_start.dt.normalize() >= days.min()) & (b.bar_start <= now)][["bar_start", "open", "high", "low", "close", "volume"]].copy()
        else:
            d = b[(b.bar_start >= now - pd.Timedelta(minutes=lookback_minutes)) & (b.bar_start <= now)][["bar_start", "open", "high", "low", "close", "volume"]].copy()
        d["provider"] = "ibkr"; return d
    async def get_option_multiplier(self, symbol, contract): return self.mult


class FakeTheta(MarketDataProvider):
    name = "thetadata"
    def __init__(self, world: World, spot_fn):
        self.w, self.spot_fn = world, spot_fn
        self.down = False; self.quote_age_s = 1.0; self.spot_offset = 0.0; self.spread = 0.02; self.oi = 3000.0; self.vol = 1000.0; self.drop_greeks = False
        self.exclude: set[str] = set(); self.calls = 0; self.dtes = (14, 21)
    async def connect(self): pass
    async def disconnect(self): pass
    async def healthy(self): return not self.down
    async def get_option_chain(self, symbol):
        self.calls += 1
        if self.down: raise ProviderUnavailable("fake theta down")
        spot = self.spot_fn(symbol); now = self.w.now_et
        rows = []
        for dte in self.dtes:
            exp = (now.normalize() + pd.Timedelta(days=dte))
            T = dte / 365
            for k in np.arange(np.round(spot * 0.9), np.round(spot * 1.1) + 1, 1.0):
                for right in ("CALL", "PUT"):
                    isc = right == "CALL"
                    mid = float(bs_price(spot, k, T, .04, 0., .35, isc)); g = bs_greeks(spot, k, T, .04, 0., .35, isc)
                    cid = f"{symbol}{exp:%y%m%d}{'C' if isc else 'P'}{int(k * 1000):08d}"
                    if cid in self.exclude: continue
                    rows.append(dict(contract_id=cid, expiration=exp, strike=k, option_type=right, bid=mid * (1 - self.spread / 2), ask=mid * (1 + self.spread / 2),
                                     volume=self.vol, open_interest=self.oi, implied_volatility=.35, delta=np.nan if self.drop_greeks else float(g["delta"]),
                                     gamma=float(g["gamma"]), theta=float(g["theta"]), vega=float(g["vega"]), underlying_price=spot + self.spot_offset,
                                     quote_timestamp=now - pd.Timedelta(seconds=self.quote_age_s), data_quality_status="OK"))
        return pd.DataFrame(rows)


# ----------------------------------------------------------------------------- richer fakes (provider-built history, account, events)
class FakeIBKR2(FakeIBKR):
    def __init__(self, world):
        super().__init__(world)
        self.vol_factor = 1.0; self.only_today = False; self.account = None; self.earnings: list | None = None; self.earn_err = False
    async def get_underlying_bars(self, symbol, lookback_minutes):
        d = await super().get_underlying_bars(symbol, lookback_minutes)
        if self.only_today:
            d = d[d.bar_start >= self.w.now_et.normalize()]
        d = d.copy(); d["volume"] = d["volume"] * self.vol_factor
        return d
    async def get_account_snapshot(self):
        from src.providers.base import ProviderUnavailable
        if self.account is None: raise ProviderUnavailable("no account")
        return self.account
    async def get_earnings_dates(self, symbol, days_ahead=3):
        from src.providers.base import EntitlementError
        if self.earn_err or self.earnings is None: raise EntitlementError("WSH not subscribed")
        return self.earnings


class FakeTheta2(FakeTheta):
    def __init__(self, world, spot_fn):
        super().__init__(world, spot_fn)
        self.calendar: dict = {}; self.open_today: bool | None = None; self.rate = 0.043; self.divs = None
        self.drop_minutes_prev_day = 0; self.history_calls = []
    async def get_history_bars_1m(self, symbol, d0, d1):
        self.history_calls.append((symbol, str(d0), str(d1)))
        b = self.w.bars[symbol]; d = b[(b.bar_start.dt.normalize() >= pd.Timestamp(d0)) & (b.bar_start.dt.normalize() <= pd.Timestamp(d1))]
        d = d[d.bar_start.dt.normalize() < self.w.now_et.normalize()][["bar_start", "open", "high", "low", "close", "volume"]].copy()
        if self.drop_minutes_prev_day:
            last = d.bar_start.dt.normalize().max(); idx = d[d.bar_start.dt.normalize() == last].index[:self.drop_minutes_prev_day]
            d = d.drop(index=idx)
        d["provider"] = "thetadata"; return d
    async def get_calendar_year(self, year): return self.calendar
    async def get_open_today(self): return self.open_today
    async def get_risk_free_rate(self): return self.rate
    async def get_dividends(self, symbol, start, end):
        return self.divs if self.divs is not None else pd.DataFrame(columns=["ex_date", "amount"])


class FakeYF:
    name = "yfinance"
    def __init__(self, world): self.w, self.shift = world, 0.0
    async def get_daily_bars(self, symbol, days=10):
        b = self.w.bars[symbol]; b = b[b.bar_start.dt.normalize() < self.w.now_et.normalize()]
        g = b.groupby(b.bar_start.dt.normalize()).agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
        g = g.reset_index().rename(columns={"bar_start": "date"}); g["high"] += self.shift; return g
