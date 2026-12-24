import asyncio, json
from datetime import date, time
from types import SimpleNamespace as NS
import httpx, numpy as np, pandas as pd, pytest
from src.core.config import IBKRConfig, ThetaConfig
from src.data.reconciliation import calibrate_volume
from src.live.bar_store import BarStore
from src.live.events import EventCalendar, extract_earnings_dates
from src.providers.ibkr import IBKRProvider
from src.providers.theta_data import ThetaDataProvider, parse_calendar
from src.providers.base import EntitlementError, ProviderUnavailable


def theta(handler, **kw):
    async def sl(s): pass
    return ThetaDataProvider(ThetaConfig(**kw), httpx.MockTransport(handler), sleep=sl)

def ohlc_rows(day, n=392, start="09:30"):
    ts = pd.date_range(f"{day} {start}", periods=n, freq="1min")
    return [{"timestamp": t.strftime("%Y-%m-%dT%H:%M:%S.000"), "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.2, "volume": 1000, "count": 5, "vwap": 100.1} for t in ts]

# ------------------------------------------------------------------ ThetaData history & reference data
def test_history_ranged_request_consolidated_venue_and_rth_filter():
    seen = []
    def h(req):
        seen.append(dict(req.url.params)); return httpx.Response(200, json=ohlc_rows("2026-12-17", 700, "09:00"))     # includes pre-market & after 16:00 rows
    df = asyncio.run(theta(h).get_history_bars_1m("AAPL", "2026-12-17", "2026-12-18"))
    p = seen[0]
    assert req_ok(p) and p["interval"] == "1m" and p["venue"] == "utp_cta" and p["start_date"] == "20261217" and p["end_date"] == "20261218"
    assert df.bar_start.min().strftime("%H:%M") == "09:30" and df.bar_start.max().strftime("%H:%M") == "15:59" and len(df) == 390
    assert {"provider", "receipt_timestamp"} <= set(df.columns) and df.bar_start.is_monotonic_increasing

def req_ok(p): return "symbol" in p and p["symbol"] == "AAPL"

def test_history_falls_back_to_per_date_when_ranges_rejected_and_remembers():
    calls = []
    def h(req):
        pr = dict(req.url.params); calls.append(pr)
        if "start_date" in pr: return httpx.Response(400, text="range not supported")
        return httpx.Response(200, json=ohlc_rows(pd.Timestamp(pr["date"]).strftime("%Y-%m-%d"), 390))
    t = theta(h); df = asyncio.run(t.get_history_bars_1m("AAPL", "2026-12-15", "2026-12-17"))
    assert df.bar_start.dt.normalize().nunique() == 3 and sum("date" in c for c in calls) == 3
    n = len(calls); asyncio.run(t.get_history_bars_1m("AAPL", "2026-12-16", "2026-12-16")); assert "start_date" not in calls[n]    # no re-probing

def test_index_history_uses_index_endpoint_and_has_zero_volume():
    paths = []
    def h(req):
        paths.append(req.url.path); rows = ohlc_rows("2026-12-17", 390); [r.pop("volume") for r in rows]; return httpx.Response(200, json=rows)
    df = asyncio.run(theta(h).get_history_bars_1m("SPX", "2026-12-17", "2026-12-17"))
    assert paths[0] == "/v3/index/history/ohlc" and (df.volume == 0).all()

def test_calendar_parse_and_market_calendar_merge():
    cal = parse_calendar(pd.DataFrame([{"date": "2027-01-04", "type": "open", "open": "09:30:00", "close": "16:00:00"},
                                       {"date": "2026-11-27", "type": "early_close", "open": "09:30:00", "close": "13:00:00"},
                                       {"date": "2027-01-09", "type": "full_close", "open": None, "close": None}]))
    assert cal[date(2027, 1, 9)] is None and cal[date(2026, 11, 27)] == (time(9, 30), time(13, 0)) and cal[date(2027, 1, 4)][1] == time(16, 0)
    assert parse_calendar(pd.DataFrame([{"foo": 1}])) == {} and parse_calendar(pd.DataFrame()) == {}
    from src.live.scheduler import MarketCalendar
    c = MarketCalendar(); c.set_provider_days(cal)
    c.set_provider_days({date(2027, 1, 6): None}); assert not c.is_trading_day(date(2027, 1, 6)) and c.session(date(2026, 11, 27))[1].hour == 13
    assert c.is_trading_day(date(2027, 1, 7))

def test_rate_and_dividend_parsing():
    def h(req):
        if "interest_rate" in req.url.path: return httpx.Response(200, json=[{"date": "2026-12-17", "rate": 4.31}, {"date": "2026-12-18", "rate": 4.29}])
        return httpx.Response(200, json=[{"ex_date": "2026-11-10", "amount": 0.26}, {"ex_date": "2026-08-11", "amount": 0.25}])
    t = theta(h)
    assert abs(asyncio.run(t.get_risk_free_rate()) - 0.0429) < 1e-9                        # percent -> decimal
    d = asyncio.run(t.get_dividends("AAPL", "2026-01-01", "2026-12-31"))
    assert list(d.amount) == [0.25, 0.26] and d.ex_date.is_monotonic_increasing
    assert asyncio.run(theta(lambda r: httpx.Response(200, json=[{"x": 1}])).get_dividends("AAPL", "2026-01-01", "2026-12-31")).empty

# ------------------------------------------------------------------ IBKR (fake IB object, real adapter code)
class Ev:
    def __iadd__(self, f): return self

class FakeIB:
    def __init__(self): self.hist_calls = []; self.cancelled = []; self.errorEvent = Ev(); self.disconnectedEvent = Ev(); self.wsh_json = "{}"; self.wsh_fail = False
    def isConnected(self): return True
    def disconnect(self): pass
    def managedAccounts(self): return ["DU123"]
    async def qualifyContractsAsync(self, c): c.conId = 42; return [c]
    async def reqHistoricalDataAsync(self, c, **kw):
        self.hist_calls.append(kw)
        base = pd.Timestamp("2026-12-21 14:30", tz="UTC")                       # 09:30 ET
        return [NS(date=(base + pd.Timedelta(minutes=i)).to_pydatetime(), open=100.0, high=101.0, low=99.0, close=100.5, volume=500) for i in range(5)]
    def cancelHistoricalData(self, b): self.cancelled.append(b)
    async def accountSummaryAsync(self, acct): return [NS(tag="NetLiquidation", value="250000.50", currency="USD"), NS(tag="NetLiquidation", value="1", currency="EUR")]
    def positions(self, acct):
        opt = NS(secType="OPT", symbol="AAPL", multiplier="100", lastTradeDateOrContractMonth="20270115", strike=250.0, right="C")
        stk = NS(secType="STK", symbol="MSFT", multiplier="", lastTradeDateOrContractMonth="", strike=0.0, right="")
        return [NS(contract=opt, position=3.0, avgCost=420.0), NS(contract=stk, position=10.0, avgCost=300.0), NS(contract=opt, position=0.0, avgCost=1.0)]
    async def getWshMetaDataAsync(self): return "{}"
    async def getWshEventDataAsync(self, d):
        if self.wsh_fail: raise RuntimeError("not subscribed")
        self.wsh_req = d; return self.wsh_json

def ib():
    p = IBKRProvider(IBKRConfig(), FakeIB()); return p

def test_streaming_subscription_is_created_once_so_cycles_dont_hit_pacing_limits():
    p = ib()
    for _ in range(5): df = asyncio.run(p.get_underlying_bars("SPY", 30))
    assert len(p.ib.hist_calls) == 1 and p.ib.hist_calls[0]["keepUpToDate"] is True and p.ib.hist_calls[0]["durationStr"] == "2 D"
    assert df.bar_start.iloc[0] == pd.Timestamp("2026-12-21 09:30") and len(df) == 5 and df.volume.iloc[0] == 500       # UTC -> ET start label
    asyncio.run(p.get_underlying_bars("SPY", 5 * 390)); assert p.ib.hist_calls[-1]["keepUpToDate"] is False             # big history = one-shot
    asyncio.run(p.disconnect()); assert len(p.ib.cancelled) == 1

def test_stream_can_be_disabled_by_config():
    p = IBKRProvider(IBKRConfig(stream_bars=False), FakeIB())
    asyncio.run(p.get_underlying_bars("SPY", 30)); asyncio.run(p.get_underlying_bars("SPY", 30))
    assert len(p.ib.hist_calls) == 2 and not p.ib.hist_calls[0]["keepUpToDate"]

def test_account_snapshot_is_read_only_and_parses_option_positions():
    snap = asyncio.run(ib().get_account_snapshot())
    assert snap["account"] == "DU123" and snap["net_liquidation"] == 250000.50
    assert len(snap["positions"]) == 1                                                  # stocks and zero positions ignored
    p = snap["positions"][0]
    assert p["contract_id"] == "AAPL270115C00250000" and p["qty"] == 3.0 and p["multiplier"] == 100 and abs(p["avg_price"] - 4.20) < 1e-9

def test_earnings_via_wsh_unavailable_vs_empty_vs_found():
    p = ib(); p.ib.wsh_json = json.dumps([{"event_type": "Earnings Release", "date": "2026-12-22"}])
    d = asyncio.run(p.get_earnings_dates("AAPL", 3)); assert d == [date(2026, 12, 22)]
    assert json.loads(p.ib.wsh_req.filter) == {"wshe_ed": "true"} and p.ib.wsh_req.conId == 42
    p.ib.wsh_json = "{}"; assert asyncio.run(p.get_earnings_dates("AAPL", 3)) == []                       # source works, nothing found
    p.ib.wsh_fail = True
    with pytest.raises(EntitlementError): asyncio.run(p.get_earnings_dates("AAPL", 3))                      # unavailable is NOT "no earnings"

def test_wsh_error_10276_raises_entitlement_error():
    p = ib()
    async def no_news_meta():
        p._on_error(4, 10276, "News feed is not allowed.")
        return ""
    p.ib.getWshMetaDataAsync = no_news_meta
    with pytest.raises(EntitlementError):
        asyncio.run(p.get_earnings_dates("AAPL", 3))
    assert p._wsh_ready is False

def test_spx_ibkr_contract_and_negative_volume_clamped():
    p = ib()
    c = asyncio.run(p._qualify("SPX"))
    assert c.symbol == "SPX" and c.secType == "IND" and c.exchange == "CBOE" and c.currency == "USD"
    base = pd.Timestamp("2026-12-21 14:30", tz="UTC")
    df = p.bars_to_frame([NS(date=base.to_pydatetime(), open=6000.0, high=6005.0, low=5998.0, close=6002.0, volume=-1)])
    assert df["volume"].iloc[0] == 0.0

def test_spx_theta_symbol_map_uses_spxw_root():
    seen = []
    def h(req):
        seen.append(dict(req.url.params))
        if req.url.path.endswith("greeks/all"):
            return httpx.Response(200, json=[{
                "symbol": "SPXW", "expiration": "2027-01-04", "strike": 6000.0, "right": "CALL",
                "timestamp": "2026-12-21T10:04:59.500", "bid": 20.0, "ask": 20.5,
                "delta": 0.55, "theta": -0.5, "vega": 1.2, "gamma": 0.01, "implied_vol": 0.18, "underlying_price": 6002.0,
            }])
        return httpx.Response(200, json=[])
    async def sl(s): pass
    t = ThetaDataProvider(ThetaConfig(symbol_map={"SPX": "SPXW"}), httpx.MockTransport(h), sleep=sl)
    ch = asyncio.run(t.get_option_chain("SPX"))
    assert all(p["symbol"] == "SPXW" for p in seen)
    assert ch.iloc[0]["underlying_symbol"] == "SPX" and ch.iloc[0]["contract_id"].startswith("SPX")

def test_disconnected_ibkr_raises_provider_unavailable():
    class DisconnectedIB(FakeIB):
        def isConnected(self): return False
        async def qualifyContractsAsync(self, c): raise ConnectionError("Not connected")
        async def reqTickersAsync(self, c): raise ConnectionError("Not connected")
        async def reqContractDetailsAsync(self, c): raise ConnectionError("Not connected")
    p = IBKRProvider(IBKRConfig(), DisconnectedIB())
    contract = {"expiration": "2027-01-15", "strike": 250.0, "option_type": "CALL"}
    for call in (
        lambda: p.get_underlying_bars("AAPL", 30),
        lambda: p.get_account_snapshot(),
        lambda: p.get_earnings_dates("AAPL", 1),
        lambda: p.get_underlying_last("AAPL"),
        lambda: p.get_option_multiplier("AAPL", contract),
    ):
        with pytest.raises(ProviderUnavailable):
            asyncio.run(call())

# ------------------------------------------------------------------ bar store sessions, volume calibration, events
def day_bars(day, n=390, vol=100.0):
    idx = pd.date_range(f"{day} 09:30", periods=n, freq="1min")
    return pd.DataFrame({"bar_start": idx, "open": 1.0, "high": 1.1, "low": .9, "close": 1.0, "volume": vol})

def test_session_coverage_missing_and_drop():
    s = BarStore(); s.merge("X", day_bars("2026-12-16")); s.merge("X", day_bars("2026-12-17", 150)); s.merge("X", day_bars("2026-12-18"))
    sess = [(date(2026, 12, d), 390) for d in (15, 16, 17, 18)]
    assert abs(s.coverage("X", "2026-12-17", 390) - 150 / 390) < 1e-9
    assert s.missing_sessions("X", sess, 0.9) == [date(2026, 12, 15), date(2026, 12, 17)]
    assert s.drop_sessions("X", [date(2026, 12, 17)]) == 150 and s.coverage("X", "2026-12-17", 390) == 0
    s2 = BarStore(); s2.merge("Y", day_bars("2026-12-16"), volume_scale=0.01); assert s2.frames["Y"].volume.iloc[0] == 1.0

def test_volume_calibration_decisions():
    a = day_bars("2026-12-16", vol=1000.0)
    assert calibrate_volume(a, day_bars("2026-12-16", vol=900.0)).status == "OK"
    c = calibrate_volume(a, day_bars("2026-12-16", vol=10.0)); assert c.status == "LOT_SCALED" and c.scale == 100.0
    c = calibrate_volume(a, day_bars("2026-12-16", vol=100000.0)); assert c.status == "LOT_SCALED" and c.scale == 0.01
    assert calibrate_volume(a, day_bars("2026-12-16", vol=200.0)).status == "MISMATCH"
    assert calibrate_volume(a, day_bars("2026-12-17")).status == "INSUFFICIENT_OVERLAP" and calibrate_volume(a, pd.DataFrame()).status == "INSUFFICIENT_OVERLAP"

def test_event_calendar_windows_and_earnings(tmp_path):
    f = tmp_path / "ev.yaml"; f.write_text("global:\n  - {name: FOMC, date: '2026-12-21', start: '13:30', end: '15:00'}\nsymbols:\n  NVDA:\n    - {name: manual, date: '2026-12-22', start: '00:00', end: '23:59'}\n")
    ev = EventCalendar(str(f))
    t = lambda s: pd.Timestamp(s, tz="America/New_York").tz_convert("UTC")
    assert ev.blocking("AAPL", t("2026-12-21 14:00")) == "event_blackout:FOMC" and ev.blocking("AAPL", t("2026-12-21 15:30")) is None
    assert ev.blocking("NVDA", t("2026-12-22 10:00")) == "event_blackout:manual" and ev.blocking("AAPL", t("2026-12-22 10:00")) is None
    ev.set_earnings("AAPL", [date(2026, 12, 23)]); assert ev.blocking("AAPL", t("2026-12-23 11:00")) == "event_blackout:earnings_today" and ev.earnings_known("AAPL")
    ev.set_earnings("MSFT", None); assert not ev.earnings_known("MSFT")
    assert extract_earnings_dates("not json") == [] and extract_earnings_dates({"a": [{"type": "Dividend", "date": "2026-12-23"}]}) == []
