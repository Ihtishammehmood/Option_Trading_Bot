import asyncio, httpx, numpy as np, pandas as pd, pytest
from src.core.config import load_config, ThetaConfig
from src.options.live_selector import select_contract_live
from src.providers.base import EntitlementError, NotSupported, ProviderUnavailable
from src.providers.theta_data import ThetaDataProvider, occ_symbol, rows_to_frame
from src.providers.yfinance_provider import YFinanceProvider
from tests.live.fakes import FakeTheta, World

CFG = load_config()
NOW = pd.Timestamp("2026-12-21 10:05:00")

def theta(handler, **kw):
    sleeps = []
    async def sl(s): sleeps.append(s)
    return ThetaDataProvider(ThetaConfig(**kw), httpx.MockTransport(handler), sleep=sl), sleeps

GREEKS = [{"symbol": "AAPL", "expiration": "2027-01-04", "strike": 250.0, "right": "CALL", "timestamp": "2026-12-21T10:04:59.500", "bid": 6.0, "ask": 6.2,
           "delta": 0.55, "theta": -0.1, "vega": 0.3, "gamma": 0.02, "implied_vol": 0.3, "underlying_price": 250.5},
          {"symbol": "AAPL", "expiration": "2027-01-04", "strike": 250.0, "right": "PUT", "timestamp": "2026-12-21T10:04:59.500", "bid": 0.0, "ask": 0.1,
           "delta": -0.4, "theta": -0.1, "vega": 0.3, "gamma": 0.02, "implied_vol": 0.3, "underlying_price": 250.5}]
OI = [{"symbol": "AAPL", "expiration": "2027-01-04", "strike": 250.0, "right": "CALL", "open_interest": 1800}, {"symbol": "AAPL", "expiration": "2027-01-04", "strike": 250.0, "right": "PUT", "open_interest": 900}]
OHLC = [{"symbol": "AAPL", "expiration": "2027-01-04", "strike": 250.0, "right": "CALL", "volume": 700}, {"symbol": "AAPL", "expiration": "2027-01-04", "strike": 250.0, "right": "PUT", "volume": 50}]

def router(oi=OI, ohlc=OHLC, oi_status=200):
    def h(req):
        p = req.url.path
        if p.endswith("greeks/all"): return httpx.Response(200, json=GREEKS)
        if p.endswith("open_interest"): return httpx.Response(oi_status, json=oi)
        if p.endswith("ohlc"): return httpx.Response(200, json={"response": ohlc})
        return httpx.Response(200, json=["2027-01-04"])
    return h

def test_chain_normalisation_and_provenance():
    t, _ = theta(router()); ch = asyncio.run(t.get_option_chain("AAPL"))
    c = ch[ch.option_type == "CALL"].iloc[0]
    assert c.contract_id == "AAPL270104C00250000" and c.bid == 6.0 and c.open_interest == 1800 and c.volume == 700 and c.implied_volatility == 0.3
    assert c.provider == "thetadata" and pd.notna(c.receipt_timestamp) and c.quote_timestamp == pd.Timestamp("2026-12-21 10:04:59.500")
    assert ch[ch.option_type == "PUT"].iloc[0].data_quality_status == "INVALID_QUOTE"            # zero bid flagged, not dropped
    assert occ_symbol("SPY", pd.Timestamp("2026-12-24"), "PUT", 600.5) == "SPY261224P00600500"
    assert len(rows_to_frame({"response": GREEKS})) == 2 and len(rows_to_frame({"a": [1, 2], "b": [3, 4]})) == 2

def test_missing_entitlement_leaves_nan_and_selector_rejects_not_fabricates():
    t, _ = theta(router(oi_status=403)); ch = asyncio.run(t.get_option_chain("AAPL"))
    assert ch.open_interest.isna().all() and ch.volume.notna().all()
    s = select_contract_live(ch, NOW, "BULLISH", 250.5, CFG, "AAPL")
    assert s.selected is None and "open_interest_unavailable" in set(s.candidates.status)

def test_retry_backoff_rate_limit_then_unavailable():
    calls = []
    def h(req):
        calls.append(1); return httpx.Response(429, headers={"Retry-After": "3"}) if len(calls) < 3 else httpx.Response(200, json=[])
    t, sl = theta(h); asyncio.run(t._get("/v3/x", {})); assert len(calls) == 3 and sl == [3.0, 3.0]
    t2, sl2 = theta(lambda r: httpx.Response(500), max_retries=2, retry_backoff_seconds=1)
    with pytest.raises(ProviderUnavailable): asyncio.run(t2._get("/v3/x", {}))
    assert sl2 == [1, 2]
    def boom(r): raise httpx.ConnectError("refused")
    with pytest.raises(ProviderUnavailable): asyncio.run(theta(boom, max_retries=1)[0]._get("/v3/x", {}))
    with pytest.raises(EntitlementError): asyncio.run(theta(lambda r: httpx.Response(403, text="no sub"))[0]._get("/v3/x", {}))

def test_no_data_returns_empty_not_error_and_health():
    t, _ = theta(lambda r: httpx.Response(404)); assert asyncio.run(t.get_option_chain("AAPL")).empty
    ok, _ = theta(lambda r: httpx.Response(200, json=[])); assert asyncio.run(ok.healthy())
    bad, _ = theta(lambda r: httpx.Response(500), max_retries=0); assert not asyncio.run(bad.healthy())

def test_yfinance_is_not_a_live_feed():
    y = YFinanceProvider()
    for call in (lambda: y.get_underlying_last("AAPL"), lambda: y.get_option_chain("AAPL"), lambda: y.get_underlying_bars("AAPL", 5)):
        with pytest.raises(NotSupported): asyncio.run(call())

# ---------------------------------------------------------------- live selector
def chain(**over):
    w = World({}, pd.Timestamp("2026-12-21 15:05:00", tz="UTC")); f = FakeTheta(w, lambda s: 250.0)
    for k, v in over.items(): setattr(f, k, v)
    return asyncio.run(f.get_option_chain("AAPL"))

def test_selects_delta_nearest_target_with_provider_greeks():
    s = select_contract_live(chain(), NOW, "BULLISH", 250.0, CFG, "AAPL")
    assert s.selected is not None and s.selected.option_type == "CALL" and s.selected.greeks_source == "PROVIDER"
    assert 0.45 <= s.selected.delta_est <= 0.65 and abs(s.selected.delta_est - 0.55) < 0.06
    put = select_contract_live(chain(), NOW, "BEARISH", 250.0, CFG, "AAPL").selected
    assert put.option_type == "PUT" and put.delta_est < 0

@pytest.mark.parametrize("kw,reason", [({"spread": 0.4}, "spread_too_wide"), ({"oi": 100.0}, "open_interest_below_min"), ({"vol": 10.0}, "volume_below_min"),
                                       ({"quote_age_s": 30.0}, "stale_quote"), ({"oi": np.nan}, "open_interest_unavailable"), ({"vol": np.nan}, "volume_unavailable")])
def test_spec_filters(kw, reason):
    s = select_contract_live(chain(**kw), NOW, "BULLISH", 250.0, CFG, "AAPL")
    assert s.selected is None and reason in set(s.candidates.status)

def test_zero_bid_crossed_quotes_and_dte_window():
    c = chain(); c.loc[:, "bid"] = 0.0
    assert set(select_contract_live(c, NOW, "BULLISH", 250.0, CFG, "AAPL").candidates.status) == {"invalid_quote"}
    c = chain(); c["ask"] = c["bid"] * 0.9
    assert "invalid_quote" in set(select_contract_live(c, NOW, "BULLISH", 250.0, CFG, "AAPL").candidates.status)
    c = chain(); c["expiration"] = NOW.normalize() + pd.Timedelta(days=2)
    assert select_contract_live(c, NOW, "BULLISH", 250.0, CFG, "AAPL").reason == "no_contracts_in_dte_window"

def test_missing_provider_greeks_fall_back_to_labelled_estimate():
    s = select_contract_live(chain(drop_greeks=True), NOW, "BULLISH", 250.0, CFG, "AAPL")
    assert s.selected is not None and s.selected.greeks_source == "ESTIMATE(BSM)" and 0.45 <= s.selected.delta_est <= 0.65
