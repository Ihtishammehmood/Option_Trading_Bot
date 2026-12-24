"""Proves the live bot builds everything from ThetaData/IBKR and does not depend on the offline backtest dataset."""
import asyncio, json
import pandas as pd, pytest
from tests.live.fakes import FakeIBKR2, FakeTheta2, FakeYF
from tests.live.test_live_system import Env, CAL, data  # noqa: F401  (fixtures)
from src.core.config import LiveConfig, load_config
from src.live.bar_store import BarStore
from src.live.health_monitor import SystemState
from src.live.live_runner import LiveRunner, Providers
from src.live.scheduler import MarketCalendar


class ColdEnv(Env):
    """Runner with an EMPTY BarStore, no offline root, providers only."""
    def __init__(self, data, tmp_path, **kw):
        super().__init__(data, tmp_path, warmup_sessions=40, **kw)
        self.ib2, self.th2, self.yf = FakeIBKR2(self.world), FakeTheta2(self.world, self.theta.spot_fn), FakeYF(self.world)
        self.runner = LiveRunner(self.cfg, self.state, Providers(self.ib2, self.th2, self.yf), self.nm, self.worker,
                                 BarStore(str(tmp_path / "cold")), MarketCalendar(), self.world.clock, offline_root=None)
    def start(self): return asyncio.run(self.runner.startup())


def test_cold_start_from_providers_only_produces_the_same_signal(data, tmp_path):
    e = ColdEnv(data, tmp_path)
    assert e.cfg.live.offline_history_root is None and e.runner.offline_root is None
    info = e.start()
    w = info["warmup"]["AAPL"]
    assert w["indicators_ready"] and any("history_from_thetadata" in n for n in w["notes"]) and w["blocked"] is None
    assert e.th2.history_calls and e.th2.history_calls[0][0] in ("SPY", "QQQ", "AAPL")
    rep = asyncio.run(e.runner.run_cycle(e.world.now))
    assert len(rep.signals) == 1, rep.rejections
    p = e.state.get_signal(rep.signals[0])["payload"]
    assert p["rate_used"] == 0.043                                   # provider rate, not the config placeholder

def test_history_falls_back_to_ibkr_when_theta_has_no_entitlement(data, tmp_path):
    e = ColdEnv(data, tmp_path)
    async def no_hist(*a, **k):
        from src.providers.base import EntitlementError; raise EntitlementError("no stock subscription")
    e.th2.get_history_bars_1m = no_hist
    w = e.start()["warmup"]["AAPL"]
    assert any("thetadata_history_failed" in n for n in w["notes"]) and any("history_from_ibkr" in n for n in w["notes"]) and w["rows"] > 5000

def test_volume_units_are_calibrated_between_providers(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.ib2.vol_factor = 100.0           # IBKR reporting in lots-of-1/100 style mismatch
    w = e.start()["warmup"]["AAPL"]
    assert e.runner.volume_scale["AAPL"] == 0.01 and any("rescaled" in n for n in w["notes"]) and w["blocked"] is None
    assert len(asyncio.run(e.runner.run_cycle(e.world.now)).signals) == 1
    e2 = ColdEnv(data, tmp_path / "x"); e2.ib2.vol_factor = 7.0     # unexplained mismatch: refuse to guess
    assert "volume_source_mismatch" in e2.start()["warmup"]["AAPL"]["blocked"]
    rep = asyncio.run(e2.runner.run_cycle(e2.world.now))
    assert rep.signals == [] and any(r["stage"] == "data_integrity" for r in rep.rejections)

def test_incomplete_previous_session_blocks_the_symbol(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.th2.drop_minutes_prev_day = 120; e.ib2.only_today = True
    w = e.start()["warmup"]["AAPL"]
    assert "previous_session_incomplete" in (w["blocked"] or "")
    assert asyncio.run(e.runner.run_cycle(e.world.now)).signals == []

def test_previous_day_level_mismatch_vs_independent_source_blocks(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.yf.shift = 5.0                   # yfinance says yesterday's high was $5 higher
    w = e.start()["warmup"]["AAPL"]
    assert w["blocked"] == "pdh_pdl_mismatch" and any("level_check" in n for n in w["notes"])
    e2 = ColdEnv(data, tmp_path / "ok"); assert e2.start()["warmup"]["AAPL"]["blocked"] is None
    e3 = ColdEnv(data, tmp_path / "off"); e3.runner.live.__dict__["block_on_level_mismatch"] = False; e3.yf.shift = 5.0
    assert e3.start()["warmup"]["AAPL"]["blocked"] is None          # warn-only mode

def test_event_blackouts_manual_and_earnings(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.start()
    et = e.world.now_et
    e.runner.events.global_events = [{"name": "FOMC", "date": str(et.date()), "start": "00:00", "end": "23:59"}]
    rep = asyncio.run(e.runner.run_cycle(e.world.now))
    assert rep.signals == [] and any(r["stage"] == "event_blackout" and "FOMC" in r["reason"] for r in rep.rejections)
    e2 = ColdEnv(data, tmp_path / "e2"); e2.ib2.earnings = [e2.world.now_et.date()]; e2.start()
    rep2 = asyncio.run(e2.runner.run_cycle(e2.world.now))
    assert rep2.signals == [] and any(r["reason"] == "event_blackout:earnings_today" for r in rep2.rejections)
    assert e2.state.get_kv("earnings_source") == "ibkr_wsh"
    e3 = ColdEnv(data, tmp_path / "e3", require_event_source=True); e3.start()           # WSH unavailable + required => refuse
    rep3 = asyncio.run(e3.runner.run_cycle(e3.world.now))
    assert rep3.signals == [] and any(r["reason"] == "earnings_source_unavailable" for r in rep3.rejections) and e3.state.get_kv("earnings_source") == "unavailable"

def test_signal_reports_when_earnings_source_missing(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.start()
    sid = asyncio.run(e.runner.run_cycle(e.world.now)).signals[0]
    assert "no earnings source" in e.state.get_signal(sid)["payload"]["validations"]["events"]

def test_provider_calendar_catches_adhoc_closure_and_early_close(data, tmp_path):
    from datetime import time
    e = ColdEnv(data, tmp_path); d = e.world.now_et.date()
    e.th2.calendar = {d: None}; e.start()
    assert asyncio.run(e.runner.run_cycle(e.world.now)).skipped == "market_closed_or_before_first_bar"
    e2 = ColdEnv(data, tmp_path / "b"); e2.th2.open_today = False; e2.start()
    assert asyncio.run(e2.runner.run_cycle(e2.world.now)).skipped == "provider_calendar_closed"
    assert MarketCalendar().session(d) is not None                                            # base rules alone say open
    c = MarketCalendar(); c.set_provider_days({d: (time(9, 30), time(12, 0))})
    assert c.session(d)[1].hour == 12                                                         # earlier provider close wins

def test_ibkr_account_drives_equity_lockout_and_real_exposure(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.ib2.account = {"account": "DU1", "net_liquidation": 1_000_000.0, "positions": [], "timestamp": e.now}
    e.start()
    rep = asyncio.run(e.runner.run_cycle(e.world.now)); assert len(rep.signals) == 1           # baseline snapshot recorded at 1.0M
    p = e.state.get_signal(rep.signals[0])["payload"]; assert p["exposure_basis"].startswith("CONFIRMED_IBKR") and p["account_equity"] == 1_000_000.0
    e2 = ColdEnv(data, tmp_path / "x"); e2.start()
    e2.state.record_equity(e2.now - pd.Timedelta(hours=2), 1_000_000.0)                       # earlier today
    e2.ib2.account = {"account": "DU1", "net_liquidation": 970_000.0, "positions": [], "timestamp": e2.now}
    rep2 = asyncio.run(e2.runner.run_cycle(e2.world.now))
    assert rep2.signals == [] and any("daily_loss_lockout" in r["reason"] for r in rep2.rejections)
    e3 = ColdEnv(data, tmp_path / "y"); e3.start()
    e3.ib2.account = {"account": "DU1", "net_liquidation": 1_000_000.0, "timestamp": e3.now,
                      "positions": [dict(symbol="AAPL", contract_id="AAPL270115C00250000", qty=2.0, avg_price=4.0, multiplier=100, option_type="CALL")]}
    rep3 = asyncio.run(e3.runner.run_cycle(e3.world.now))
    assert rep3.signals == [] and any(r["reason"] == "max_positions_per_underlying" for r in rep3.rejections)

def test_missing_greeks_fallback_uses_provider_rate_and_dividend(data, tmp_path):
    e = ColdEnv(data, tmp_path); e.th2.drop_greeks = True
    e.th2.divs = pd.DataFrame({"ex_date": [e.world.now_et - pd.Timedelta(days=60), e.world.now_et + pd.Timedelta(days=3)], "amount": [0.25, 0.25]})
    e.start(); rep = asyncio.run(e.runner.run_cycle(e.world.now)); assert len(rep.signals) == 1
    p = e.state.get_signal(rep.signals[0])["payload"]
    assert p["greeks_source"] == "ESTIMATE(BSM)" and p["rate_used"] == 0.043 and e.runner.div_yield["AAPL"] > 0 and p["ex_dividend"].startswith("YES")

def test_startup_degraded_with_empty_bar_store_and_yfinance_levels(data, tmp_path):
    from src.providers.base import ProviderUnavailable
    e = ColdEnv(data, tmp_path)
    async def fail_connect(): raise ProviderUnavailable("ibkr refused")
    async def fail_bars(*a, **k): raise ProviderUnavailable("ibkr not connected")
    async def empty_hist(*a, **k): return pd.DataFrame()
    e.ib2.connect = fail_connect
    e.ib2.get_underlying_bars = fail_bars
    e.th2.get_history_bars_1m = empty_hist
    info = e.start()
    assert info["state"] == "DEGRADED"
    assert info["warmup"]["AAPL"]["rows"] == 0

def test_spx_uses_ibkr_bars_and_spy_volume_for_vwap_and_rvol(data, tmp_path):
    e = ColdEnv(data, tmp_path)
    e.runner.symbols = ["SPX"]
    spx_bars = e.world.bars["SPY"].copy()
    spx_bars[["open", "high", "low", "close"]] *= 10.0
    spx_bars["volume"] = 0.0
    e.world.bars["SPX"] = spx_bars
    info = e.start()
    w = info["warmup"]["SPX"]
    assert any("history_from_ibkr" in n for n in w["notes"])
    assert w["indicators_ready"] is True
    feat_bars = e.runner._bars_for_features("SPX")
    assert (feat_bars["volume"] > 0).all()
    from src.strategy.equity_analysis import build_features
    feat = build_features(feat_bars, e.cfg)
    assert feat["vwap"].iloc[-1] > 1000.0 and pd.notna(feat["rvol"].iloc[-1])
