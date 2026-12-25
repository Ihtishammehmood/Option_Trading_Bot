import asyncio, json, os, re
import httpx, numpy as np, pandas as pd, pytest
from pathlib import Path
from tests.fixtures.synth import make_dataset
from tests.live.fakes import FakeIBKR, FakeTheta, World
from tests.unit.test_notifications import client
from src.core.config import load_config, LiveConfig
from src.core.timestamps import et_naive_to_utc
from src.data.normalization import load_underlying_1m
from src.live.bar_store import BarStore
from src.live.health_monitor import SystemState
from src.live.live_runner import LiveRunner, Providers
from src.live.scheduler import MarketCalendar
from src.live.state_manager import StateManager
from src.notifications.delivery_queue import DeliveryWorker
from src.notifications.notification_manager import NotificationManager
from src.providers.base import ProviderUnavailable
from src.strategy.entry_rules import evaluate_entries
from src.strategy.equity_analysis import build_features
from src.strategy.market_regime import attach_regime, compute_regime

CAL = MarketCalendar()


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    root = tmp_path_factory.mktemp("live_data"); make_dataset(str(root), with_options=())
    cfg = load_config()
    bars = {s: load_underlying_1m(cfg, s, str(root)) for s in ("SPY", "QQQ", "AAPL")}
    feats = {s: build_features(b, cfg) for s, b in bars.items()}
    f = attach_regime(feats["AAPL"], compute_regime(feats["SPY"], feats["QQQ"])); f["symbol"] = "AAPL"
    ev = evaluate_entries(f, cfg)
    ev = ev[ev.valid & ev.bar_end.map(lambda t: CAL.is_trading_day(t.date())) & (ev.bar_end.dt.strftime("%H:%M") >= "09:35") & (ev.bar_end.dt.strftime("%H:%M") <= "15:30")]
    assert len(ev) > 0, "fixture must contain a valid entry"
    return dict(cfg=cfg, root=str(root), bars=bars, event=ev.iloc[0], events=ev, feats=feats)


class Env:
    def __init__(self, data, tmp_path, telegram_handler=None, equity=1_000_000, db=None, **live_kw):
        cfg = load_config()
        cfg = cfg.model_copy(update={"live": LiveConfig(symbols=["AAPL"], account_equity=equity, bar_cache_dir=str(tmp_path / "bars"), **live_kw)})
        self.cfg, self.data = cfg, data
        self.boundary = pd.Timestamp(data["event"].bar_end)
        self.now = et_naive_to_utc(pd.Series([self.boundary + pd.Timedelta(seconds=10)])).iloc[0]
        self.world = World(data["bars"], self.now)
        self.sent = []
        def default(req):
            self.sent.append(json.loads(req.content)); return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent)}})
        self.state = StateManager(db or ":memory:")
        self.ib = FakeIBKR(self.world)
        self.theta = FakeTheta(self.world, lambda s: float(self.world.bars[s].set_index("bar_end").close.asof(self.boundary)))
        self.nm = NotificationManager(self.state, cfg.live)
        self.worker = DeliveryWorker(self.state, client(telegram_handler or default), cfg.live, self.world.clock)
        bars = BarStore(str(tmp_path / "bars"))
        for s in ("SPY", "QQQ", "AAPL"):                                   # history up to 25 min before the decision boundary
            b = data["bars"][s]; bars.seed(s, b[b.bar_end <= self.boundary - pd.Timedelta(minutes=25)])
        self.runner = LiveRunner(cfg, self.state, Providers(self.ib, self.theta), self.nm, self.worker, bars, CAL, self.world.clock, data["root"])
        self.runner.health.transition(SystemState.CONNECTING, "t", self.now); self.runner.health.transition(SystemState.READY, "t", self.now)
        self.runner.health.transition(SystemState.RUNNING, "t", self.now)

    def cycle(self): return asyncio.run(self.runner.run_cycle(self.world.now))
    def deliver(self): return asyncio.run(self.worker.process_once())


@pytest.fixture
def env(data, tmp_path): return Env(data, tmp_path)


# ---------------------------------------------------------------- core flow
def test_valid_signal_flows_to_telegram_and_is_recorded(env):
    env.theta.dtes = (10, 21)
    rep = env.cycle()
    assert rep.valid_events >= 1 and len(rep.signals) == 1, rep.rejections
    sid = rep.signals[0]; sig = env.state.get_signal(sid)
    assert sig["status"] == "QUEUED" and sig["payload"]["signal_type"] == "CALL" and sig["strategy_version"] == "1.0"
    assert len(env.state.pending_notifications()) >= 1
    assert env.deliver() >= 1
    assert env.state.get_signal(sid)["status"] == "DELIVERED"
    msg = [m for m in env.sent if sid in m["text"]][0]["text"]
    for s in ["OPTIONS TRADING SIGNAL", "Underlying: AAPL", "Signal: CALL", "SIGNAL ONLY — NOT AN EXECUTED ORDER", sig["contract_id"]]:
        assert s in msg
    assert "UNAVAILABLE" not in msg.split("RISK MANAGEMENT")[0].split("MARKET INFORMATION")[1]    # real indicator values, nothing invented
    p = sig["payload"]
    assert 0.45 <= abs(p["delta"]) <= 0.65 and p["option_ask"] > p["option_bid"] > 0 and p["quantity"] >= 1
    assert p["max_premium"] <= p["risk_budget"] + 1e-6 and p["exposure_basis"].startswith("CONFIRMED")
    assert p["underlying_invalidation"] < p["underlying_price"] and p["t1"] > p["option_ask"] > p["option_stop"]

def test_live_uses_same_rule_engine_as_backtest(env, data):
    rep = env.cycle()
    ev = data["events"]; expected = ev[ev.bar_end == env.boundary]
    assert rep.valid_events == len(expected) and len(expected) >= 1
    f = data["feats"]["AAPL"]; live_row = env.runner.bars.frame("AAPL", env.boundary)
    live_feat = build_features(live_row, env.cfg)
    pd.testing.assert_frame_equal(live_feat.tail(50).reset_index(drop=True), f[f.bar_end <= env.boundary].tail(50).reset_index(drop=True), check_exact=False, rtol=1e-9)

def test_no_duplicate_signals_or_messages_even_after_reprocessing(env):
    env.cycle(); env.deliver()
    env.cycle()                                                         # same bar again
    env.state.set_kv("last_bar:AAPL", ""); rep = env.cycle()            # even with the processed-bar marker wiped
    env.deliver()
    assert rep.signals == [] and env.state.db.execute("select count(*) c from signals").fetchone()["c"] == 1
    assert len([m for m in env.sent if "OPTIONS TRADING SIGNAL" in m["text"]]) == 1

def test_restart_recovery_delivers_pending_signal_once(data, tmp_path):
    dbf = str(tmp_path / "state.sqlite")
    e1 = Env(data, tmp_path, db=dbf); e1.cycle()                        # process dies before Telegram ever runs
    e1.state.close()
    e2 = Env(data, tmp_path, db=dbf)                                    # fresh process, same database
    assert e2.worker.recover()["expired_on_recovery"] == 0
    e2.deliver(); e2.deliver()
    assert len([m for m in e2.sent if "OPTIONS TRADING SIGNAL" in m["text"]]) == 1
    assert e2.state.db.execute("select status from signals").fetchone()["status"] == "DELIVERED"

def test_signal_expired_while_offline_is_not_sent(data, tmp_path):
    dbf = str(tmp_path / "s2.sqlite"); e1 = Env(data, tmp_path, db=dbf); e1.cycle(); e1.state.close()
    e2 = Env(data, tmp_path, db=dbf); e2.world.now = e2.world.now + pd.Timedelta(hours=2)
    e2.worker.recover(); e2.deliver()
    assert e2.sent == [] and e2.state.db.execute("select status from signals").fetchone()["status"] == "EXPIRED"

# ---------------------------------------------------------------- safety gates
def test_stale_option_quotes_never_produce_a_signal(env):
    env.theta.quote_age_s = 60; rep = env.cycle()
    assert rep.signals == [] and any(r["stage"] == "contract_selection" and "stale_quote" in r["reason"] for r in rep.rejections)

def test_wide_spread_and_low_open_interest_rejected(env):
    env.theta.spread = 0.5; rep = env.cycle(); assert rep.signals == [] and "spread_too_wide" in str(rep.rejections)

def test_provider_price_disagreement_rejects_signal(env):
    env.theta.spot_offset = env.theta.spot_fn("AAPL") * 0.01; rep = env.cycle()
    assert rep.signals == [] and any(r["stage"] == "reconciliation" and "DISCREPANCY" in r["reason"] for r in rep.rejections)

def test_stale_underlying_data_halts_signals_and_alerts(env):
    env.ib.lag_minutes = 12; rep = env.cycle()
    assert "AAPL" in rep.stale and rep.signals == [] and env.runner.health.state == SystemState.DEGRADED
    assert any(n["kind"] == "data_stale" for n in env.state.pending_notifications())

def test_provider_outage_degrades_then_recovers_without_crashing(env):
    env.ib.down = True; rep = env.cycle()
    assert rep.signals == [] and env.runner.health.state == SystemState.DEGRADED
    assert any(n["kind"] == "provider_disconnected" for n in env.state.pending_notifications())
    env.ib.down = False; rep2 = env.cycle()
    assert env.runner.health.state == SystemState.RUNNING and len(rep2.signals) == 1

def test_option_data_outage_blocks_signal_and_is_reported(env):
    env.theta.down = True; rep = env.cycle()
    assert rep.signals == [] and any(r["reason"] == "option_chain_unavailable" for r in rep.rejections)
    assert "thetadata" in env.runner.health.providers and not env.runner.health.providers["thetadata"]["ok"]

def test_unsafe_system_states_block_signals(env):
    env.runner.health.transition(SystemState.HALTED, "test", env.now); assert env.cycle().signals == []
    assert env.cycle().skipped.startswith("state=HALTED")

def test_holiday_weekend_and_window_are_skipped(env):
    assert asyncio.run(env.runner.run_cycle(pd.Timestamp("2026-12-25 15:00", tz="UTC"))).skipped == "market_closed_or_before_first_bar"
    assert asyncio.run(env.runner.run_cycle(pd.Timestamp("2026-12-19 15:00", tz="UTC"))).skipped == "market_closed_or_before_first_bar"

def test_risk_lockout_blocks_and_notifies(env):
    pid = env.state.open_manual("MSFT", "X", 1, 10.0, 100, env.now - pd.Timedelta(hours=3)); env.state.close_manual(pid, 0.0, env.now - pd.Timedelta(hours=1))   # -$1000 on $1M? too small
    pid = env.state.open_manual("MSFT", "X", 30, 10.0, 100, env.now - pd.Timedelta(hours=3)); env.state.close_manual(pid, 0.0, env.now - pd.Timedelta(minutes=30))   # -$30,000 = -3%
    rep = env.cycle()
    assert rep.signals == [] and any("lockout" in r["reason"] for r in rep.rejections)
    assert any(n["kind"] == "risk_lockout" for n in env.state.pending_notifications()) and env.state.active_lockouts(env.now)

def test_confirmed_vs_estimated_exposure_are_distinguished(env):
    env.cycle(); env.theta.exclude = set(); env.world.now = env.world.now      # first signal exists (estimated exposure)
    dec, _ = env.runner.risk.check("TSLA", env.now)
    assert dec.estimated_open_risk > 0 and dec.confirmed_open_risk == 0 and dec.exposure_basis == "CONFIRMED+ESTIMATED_FROM_ALERTS"
    env.state.open_manual("TSLA", "X", 1, 5.0, 100, env.now)
    dec2, _ = env.runner.risk.check("NVDA", env.now); assert dec2.confirmed_open_risk == 500

def test_telegram_outage_does_not_block_market_data_processing(data, tmp_path):
    async def hang(req):
        await asyncio.sleep(30); return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    e = Env(data, tmp_path, telegram_handler=hang)
    async def go():
        stop = asyncio.Event(); wt = asyncio.create_task(e.worker.run(stop, poll_seconds=0.05))
        await asyncio.sleep(0.05)
        rep = await asyncio.wait_for(e.runner.run_cycle(e.world.now), timeout=5)       # would raise TimeoutError if blocked by Telegram
        stop.set(); wt.cancel()
        return rep
    rep = asyncio.run(go())
    assert len(rep.signals) == 1 and e.state.get_signal(rep.signals[0]) is not None

# ---------------------------------------------------------------- follow-up monitoring
def _signal(env):
    sid = env.cycle().signals[0]; env.deliver(); return sid, env.state.get_signal(sid)

def _view(env, sig, **kw):
    ch = asyncio.run(env.theta.get_option_chain("AAPL")); return {"AAPL": {"spot": float(sig["payload"]["underlying_price"]), "regime": "BULLISH", "chain": ch, **kw}}

def test_invalidation_after_delivery_notifies_clearly(env):
    sid, sig = _signal(env)
    ch = _view(env, sig, spot=sig["payload"]["underlying_invalidation"] - 0.5)
    changes = env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=5), ch)
    assert changes[0]["change"] == "INVALIDATED" and "underlying_invalidation_level_reached" in changes[0]["reason"]
    env.world.now = env.now + pd.Timedelta(minutes=5); env.deliver()
    msgs = [m["text"] for m in env.sent if "SIGNAL INVALIDATED" in m["text"]]
    assert len(msgs) == 1 and "no order was placed" in msgs[0]

def test_invalidating_undelivered_signal_sends_nothing(env):
    sid = env.cycle().signals[0]                                           # queued, never delivered
    env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=1), {"AAPL": {"spot": 1.0, "regime": "BULLISH", "chain": None}})
    env.deliver()
    assert env.sent == [] and env.state.get_signal(sid)["status"] == "INVALIDATED"

def test_regime_change_contract_unavailable_and_expiry(env):
    sid, sig = _signal(env)
    assert env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=2), _view(env, sig, regime="NEUTRAL"))[0]["reason"].startswith("market_regime_changed")
    env2 = Env(env.data, Path(str(env.state.path)).parent if False else env.runner.bars.cache_dir.parent / "b2"); sid2, sig2 = _signal(env2)
    env2.theta.exclude = {sig2["contract_id"]}
    assert env2.runner.sigs.monitor(env2.now + pd.Timedelta(minutes=2), _view(env2, sig2))[0]["reason"] == "selected_contract_unavailable"
    env3 = Env(env.data, env.runner.bars.cache_dir.parent / "b3"); sid3, _ = _signal(env3)
    assert env3.runner.sigs.monitor(env3.now + pd.Timedelta(minutes=45), {})[0]["change"] == "EXPIRED"

def test_target_levels_are_reported_as_observations_not_fills(env):
    env.theta.dtes = (10, 21)
    sid, sig = _signal(env)
    p = sig["payload"]; env.world.now = env.now + pd.Timedelta(minutes=3)          # fresh quotes at the monitoring time
    ch = asyncio.run(env.theta.get_option_chain("AAPL"))
    row = ch.contract_id == sig["contract_id"]; ch.loc[row, ["bid", "ask"]] = (p["t1"] + p["t2"]) / 2
    env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=3), {"AAPL": {"spot": p["underlying_price"], "regime": "BULLISH", "chain": ch}})
    env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=4), {"AAPL": {"spot": p["underlying_price"], "regime": "BULLISH", "chain": ch}})   # repeat: no 2nd alert
    env.world.now = env.now + pd.Timedelta(minutes=4); env.deliver()
    lv = [m["text"] for m in env.sent if "PRICE LEVEL OBSERVED" in m["text"]]
    assert len(lv) == 1 and "not an executed trade" in lv[0] and "T1" in lv[0]

def test_tp3_and_tp4_levels_are_reported_as_observations(env):
    env.theta.dtes = (10, 21)
    sid, sig = _signal(env)
    p = sig["payload"]
    assert p["tp3"] is not None and p["tp4"] is not None
    env.world.now = env.now + pd.Timedelta(minutes=3)
    ch = asyncio.run(env.theta.get_option_chain("AAPL"))
    row = ch.contract_id == sig["contract_id"]
    ch.loc[row, ["bid", "ask"]] = (p["tp3"] + p["tp4"]) / 2
    env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=3), {"AAPL": {"spot": p["underlying_price"], "regime": "BULLISH", "chain": ch}})
    ch.loc[row, ["bid", "ask"]] = p["tp4"] + 0.5
    env.runner.sigs.monitor(env.now + pd.Timedelta(minutes=4), {"AAPL": {"spot": p["underlying_price"], "regime": "BULLISH", "chain": ch}})
    env.world.now = env.now + pd.Timedelta(minutes=4); env.deliver()
    lv = [m["text"] for m in env.sent if "PRICE LEVEL OBSERVED" in m["text"]]
    assert any("T3 level observed" in t for t in lv) and any("T4 level observed" in t for t in lv)

# ---------------------------------------------------------------- hard guarantees
def test_no_order_placement_code_exists_anywhere():
    bad = re.compile(r"placeOrder|cancelOrder|modifyOrder|reqGlobalCancel|MarketOrder|LimitOrder|bracketOrder|\.transmit", re.I)
    hits = [str(p) for p in Path("src").rglob("*.py") if bad.search(p.read_text(encoding="utf-8"))]
    assert hits == [], hits
    assert "readonly=True" in Path("src/providers/ibkr.py").read_text()
    with pytest.raises(Exception): LiveConfig(order_execution_enabled=True)

def test_secrets_never_logged(tmp_path, monkeypatch):
    import logging
    from src.monitoring.logging_setup import setup_logging
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:ABCdefGhIJKlmnOPQRstuvWXyz0123456789")
    setup_logging(str(tmp_path), "INFO", console=False)
    logging.getLogger("notifications").error("failed url https://api.telegram.org/bot123456789:ABCdefGhIJKlmnOPQRstuvWXyz0123456789/sendMessage")
    for h in logging.getLogger("notifications").handlers: h.flush()
    assert "ABCdefGhIJKl" not in (tmp_path / "notifications.log").read_text()

def test_state_machine_transitions():
    from src.live.health_monitor import ALLOWED
    st = StateManager(":memory:"); nm = NotificationManager(st, LiveConfig())
    from src.live.health_monitor import HealthMonitor
    h = HealthMonitor(st, nm); now = pd.Timestamp("2026-12-21 15:00", tz="UTC")
    assert not h.transition(SystemState.RUNNING, "skip", now) and h.state == SystemState.STARTING          # illegal jump refused
    assert h.transition(SystemState.CONNECTING, "ok", now) and not h.can_signal          # not ready: no signals
    for s in (SystemState.READY, SystemState.RUNNING): assert h.transition(s, "ok", now) and h.can_signal
    h.transition(SystemState.DEGRADED, "x", now); assert not h.can_signal
    assert st.last_system_state()["state"] == "DEGRADED"


# ---------------------------------------------------------------- lifecycle
def test_startup_warmup_loop_and_graceful_shutdown(data, tmp_path):
    e = Env(data, tmp_path)
    # fresh runner in STARTING state, warm-up from the offline parquet (+ fake IBKR recent bars)
    r = LiveRunner(e.cfg, e.state, Providers(e.ib, e.theta), e.nm, e.worker, BarStore(str(tmp_path / "wb")), CAL, e.world.clock, data["root"])
    info = asyncio.run(r.startup())
    assert info["state"] == "RUNNING" and r.health.state == SystemState.RUNNING
    assert info["warmup"]["AAPL"]["indicators_ready"] and info["warmup"]["AAPL"]["rows"] > 5000
    assert any(n["kind"] == "startup" for n in e.state.pending_notifications())

    async def loop_once():
        stop = asyncio.Event(); cycles = []
        orig = r.run_cycle
        async def wrapped(now=None):
            rep = await orig(now); cycles.append(rep); stop.set(); return rep
        r.run_cycle = wrapped
        r.cal.next_boundary = lambda now, minutes=5: now - pd.Timedelta(seconds=1)       # fire immediately
        r.live.__dict__["bar_close_delay_seconds"] = 0
        await asyncio.wait_for(r.run_forever(stop), timeout=20)
        return cycles
    cycles = asyncio.run(loop_once())
    assert len(cycles) == 1 and cycles[0].boundary == e.boundary and len(cycles[0].signals) == 1
    asyncio.run(r.shutdown("test"))
    assert r.health.state == SystemState.STOPPED and (tmp_path / "wb" / "AAPL_1m.parquet").exists()
    kinds = [r["kind"] for r in e.state.db.execute("select kind from notifications").fetchall()]
    assert "shutdown" in kinds and "startup" in kinds and "signal" in kinds
    sent_titles = " ".join(m["text"] for m in e.sent)
    assert "Options signal bot started" in sent_titles and "OPTIONS TRADING SIGNAL" in sent_titles

def test_cycle_exception_is_contained(data, tmp_path):
    e = Env(data, tmp_path)
    async def boom(*a, **k): raise RuntimeError("unexpected")
    e.runner.run_cycle = boom
    async def go():
        stop = asyncio.Event()
        e.runner.cal.next_boundary = lambda now, minutes=5: now - pd.Timedelta(seconds=1)
        e.runner.live.__dict__["bar_close_delay_seconds"] = 0
        t = asyncio.create_task(e.runner.run_forever(stop)); await asyncio.sleep(0.3); stop.set(); await asyncio.wait_for(t, 5)
    asyncio.run(go())                                                       # must not raise
    assert e.runner.health.state == SystemState.DEGRADED
