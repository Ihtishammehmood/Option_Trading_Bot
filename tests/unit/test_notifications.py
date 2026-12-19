import asyncio, json, math
import httpx, pandas as pd
from src.core.config import LiveConfig
from src.live.state_manager import StateManager
from src.notifications import message_templates as mt
from src.notifications.delivery_queue import DeliveryWorker
from src.notifications.notification_manager import NotificationManager
from src.notifications.telegram import TelegramClient

NOW = pd.Timestamp("2026-03-03 15:00", tz="UTC")

def payload(**kw):
    p = dict(signal_id="SIG-1", symbol="NVDA", direction="BULLISH", signal_type="CALL", strategy_version="1.0",
             contract_id="NVDA260320C00130000", expiration="2026-03-20", strike=130.0, delta=0.55, gamma=0.03, theta=-0.11, vega=0.2,
             iv=0.42, greeks_source="PROVIDER", option_bid=4.1, option_ask=4.2, spread_pct=0.024, open_interest=2500, volume=900,
             underlying_price=130.5, ema9=130.1, ema21=129.5, ema50=128.0, vwap=129.9, rsi=61.2, adx=27.3, atr=0.6, rvol=1.9,
             regime="BULLISH", breakout_level=130.0, entry_type="PDH", underlying_invalidation=129.7, option_stop=2.94, t1=6.09, t2=7.35,
             account_equity=100000, risk_budget=500, quantity=1, max_premium=420, est_costs=1.3,
             validations=dict(regime="PASSED", trend="PASSED", momentum="PASSED", breakout="PASSED", liquidity="PASSED", risk="PASSED", quotes="PASSED"),
             signal_ts="2026-03-03 10:00 ET", expires_at="2026-03-03 10:30 ET")
    p.update(kw); return p

class Clock:
    def __init__(self, t=NOW): self.t = t
    def __call__(self): return self.t
    def advance(self, **kw): self.t = self.t + pd.Timedelta(**kw)

def client(handler):
    return TelegramClient("123:SECRET", "42", transport=httpx.MockTransport(handler))

def ok_handler(sent):
    def h(req):
        sent.append(json.loads(req.content)); return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})
    return h

def setup(handler, **cfgkw):
    st = StateManager(":memory:"); cfg = LiveConfig(**cfgkw); clk = Clock()
    return st, cfg, clk, DeliveryWorker(st, client(handler), cfg, clk), NotificationManager(st, cfg)

def add_signal(st, status="GENERATED"):
    st.insert_signal(dict(signal_id="SIG-1", created_at=NOW, symbol="NVDA", direction="BULLISH", signal_type="CALL", strategy_version="1.0",
                          contract_id="C", status=status, dedupe_key="k", valid_until=NOW + pd.Timedelta(minutes=30), payload=payload()))

# ------------------------------------------------------------------ templates
def test_signal_message_has_every_section_and_disclaimer():
    t = mt.render(mt.DEFAULT_TEMPLATES["signal"], mt.signal_context(payload()))
    for s in ["OPTIONS TRADING SIGNAL", "Underlying: NVDA", "Signal: CALL", "OPTION CONTRACT", "MARKET INFORMATION", "TRADE PLAN",
              "RISK MANAGEMENT", "VALIDATION", "Quote Freshness: PASSED", "Signal ID: SIG-1", "SIGNAL ONLY — NOT AN EXECUTED ORDER", "Delta: 0.550"]:
        assert s in t
    assert "{" not in t and len(t) < mt.TELEGRAM_LIMIT

def test_missing_and_nan_fields_are_marked_unavailable_not_invented():
    t = mt.render(mt.DEFAULT_TEMPLATES["signal"], mt.signal_context(payload(gamma=float("nan"), rvol=None, option_stop=math.inf)))
    assert "Gamma: UNAVAILABLE" in t and "RVOL: UNAVAILABLE" in t and "Option Stop Reference: UNAVAILABLE" in t

def test_special_characters_escaped_and_template_configurable():
    t = mt.render(mt.DEFAULT_TEMPLATES["signal"], mt.signal_context(payload(entry_type="<b>&PDH")))
    assert "&lt;b&gt;&amp;PDH" in t and "<b>" not in t
    assert mt.render("Hi {symbol} {nothing}", {"symbol": "A"}) == "Hi A UNAVAILABLE"

def test_split_respects_limit_and_loses_nothing():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(300))
    parts = mt.split_message(text)
    assert len(parts) > 1 and all(len(p) <= mt.TELEGRAM_LIMIT for p in parts) and "\n".join(parts) == text

# ------------------------------------------------------------------ client
def test_client_outcomes_and_token_never_leaks():
    run = lambda h: asyncio.run(client(h).send("x"))
    assert run(ok_handler([])).message_id == "1"
    r = run(lambda q: httpx.Response(429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}}))
    assert not r.ok and r.retryable and r.retry_after == 7
    r = run(lambda q: httpx.Response(400, json={"ok": False, "description": "bad request 123:SECRET"}))
    assert not r.ok and not r.retryable and "SECRET" not in r.error
    assert run(lambda q: httpx.Response(502, text="bad gateway")).retryable
    def boom(q): raise httpx.ReadTimeout("timeout 123:SECRET")
    r = run(boom); assert r.retryable and "SECRET" not in r.error
    assert not asyncio.run(TelegramClient("", "").send("x")).ok

# ------------------------------------------------------------------ queue / worker
def test_delivered_only_after_confirmation_and_signal_status_follows():
    sent = []; st, cfg, clk, w, nm = setup(ok_handler(sent)); add_signal(st)
    ids = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30)); assert len(ids) == 1
    assert st.get_notification(ids[0])["status"] == "QUEUED"
    assert asyncio.run(w.process_once()) == 1
    n = st.get_notification(ids[0]); assert n["status"] == "DELIVERED" and n["telegram_message_id"] == "1"
    assert st.get_signal("SIG-1")["status"] == "DELIVERED" and len(sent) == 1
    assert sent[0]["parse_mode"] == "HTML" and "SIGNAL ONLY" in sent[0]["text"]

def test_no_duplicate_messages():
    sent = []; st, cfg, clk, w, nm = setup(ok_handler(sent)); add_signal(st)
    nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30)); nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30))
    asyncio.run(w.process_once()); asyncio.run(w.process_once())
    assert len(sent) == 1

def test_retry_with_exponential_backoff_then_success():
    calls = []
    def h(q):
        calls.append(1)
        return httpx.Response(503, text="down") if len(calls) < 3 else httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
    st, cfg, clk, w, nm = setup(h, telegram_backoff_base_seconds=2); add_signal(st)
    nid = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30))[0]
    asyncio.run(w.process_once())
    n = st.get_notification(nid); assert n["status"] == "QUEUED" and n["attempts"] == 1 and st.get_signal("SIG-1")["status"] == "QUEUED"
    assert pd.Timestamp(n["next_attempt_at"]) == NOW + pd.Timedelta(seconds=2)
    assert asyncio.run(w.process_once()) == 0 and len(calls) == 1             # not due yet: nothing sent
    clk.advance(seconds=2); asyncio.run(w.process_once())
    assert pd.Timestamp(st.get_notification(nid)["next_attempt_at"]) == clk.t + pd.Timedelta(seconds=4)   # doubled
    clk.advance(seconds=4); asyncio.run(w.process_once())
    assert st.get_notification(nid)["status"] == "DELIVERED" and len(calls) == 3

def test_gives_up_after_configured_attempts_and_records_failure():
    st, cfg, clk, w, nm = setup(lambda q: httpx.Response(500, text="x"), telegram_retry_attempts=3); add_signal(st)
    nid = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(hours=3))[0]
    for _ in range(5):
        asyncio.run(w.process_once()); clk.advance(minutes=10)
    n = st.get_notification(nid); assert n["status"] == "FAILED" and n["attempts"] == 3 and "telegram_500" in n["last_error"]
    assert st.get_signal("SIG-1")["status"] == "FAILED"                       # never reported as delivered
    assert any(r["type"] == "NOTIFICATION_FAILED" for r in st.db.execute("select * from audit").fetchall())

def test_permanent_error_not_retried_and_rate_limit_honours_retry_after():
    st, cfg, clk, w, nm = setup(lambda q: httpx.Response(403, json={"ok": False, "description": "bot blocked"})); add_signal(st)
    nid = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(hours=1))[0]; asyncio.run(w.process_once())
    assert st.get_notification(nid)["status"] == "FAILED" and st.get_notification(nid)["attempts"] == 1
    st2, _, clk2, w2, nm2 = setup(lambda q: httpx.Response(429, json={"ok": False, "description": "slow", "parameters": {"retry_after": 30}})); add_signal(st2)
    n2 = nm2.notify_signal(payload(), NOW, NOW + pd.Timedelta(hours=1))[0]; asyncio.run(w2.process_once())
    assert pd.Timestamp(st2.get_notification(n2)["next_attempt_at"]) == NOW + pd.Timedelta(seconds=30)

def test_timeout_is_retried_not_dropped():
    def boom(q): raise httpx.ConnectTimeout("t")
    st, cfg, clk, w, nm = setup(boom); add_signal(st)
    nid = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(hours=1))[0]; asyncio.run(w.process_once())
    assert st.get_notification(nid)["status"] == "QUEUED"

def test_restart_recovery_requeues_sending_and_sends_once():
    sent = []; st, cfg, clk, w, nm = setup(ok_handler(sent)); add_signal(st)
    nid = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30))[0]
    st.claim_due(NOW)                                                          # crash while SENDING
    assert st.get_notification(nid)["status"] == "SENDING"
    w2 = DeliveryWorker(st, client(ok_handler(sent)), cfg, clk)                # "new process"
    assert w2.recover()["recovered"] == 1
    asyncio.run(w2.process_once()); asyncio.run(w2.process_once())
    assert st.get_notification(nid)["status"] == "DELIVERED" and len(sent) == 1

def test_stale_or_invalid_signals_are_not_sent_after_restart():
    sent = []; st, cfg, clk, w, nm = setup(ok_handler(sent)); add_signal(st)
    a = nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30))[0]
    clk.advance(minutes=45)                                                    # validity ended while queued/offline
    w.recover(); asyncio.run(w.process_once())
    assert st.get_notification(a)["status"] == "EXPIRED" and sent == [] and st.get_signal("SIG-1")["status"] == "EXPIRED"
    st2, _, clk2, w2, nm2 = setup(ok_handler(sent)); add_signal(st2)
    b = nm2.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30))[0]
    st2.set_signal_status("SIG-1", "INVALIDATED", "underlying_level_reached"); asyncio.run(w2.process_once())
    assert st2.get_notification(b)["status"] == "INVALIDATED" and sent == []

def test_old_recovered_notification_expires_by_recovery_age():
    sent = []; st, cfg, clk, w, nm = setup(ok_handler(sent))
    nid = nm._enqueue("infra:x", "system", "hello", NOW)[0]; st.claim_due(NOW)
    clk.advance(minutes=cfg.telegram_recovery_max_age_minutes + 5); w.recover()
    assert st.get_notification(nid)["status"] == "EXPIRED"

def test_infra_events_aggregated_and_toggles_respected():
    st, cfg, clk, w, nm = setup(ok_handler([]))
    a = nm.notify_system("data_stale", "Stale", "x", NOW, "AAPL"); b = nm.notify_system("data_stale", "Stale", "x", NOW + pd.Timedelta(minutes=3), "AAPL")
    c = nm.notify_system("data_stale", "Stale", "x", NOW + pd.Timedelta(minutes=20), "AAPL")
    assert len(a) == 1 and b == [] and len(c) == 1
    st2, cfg2, _, _, nm2 = setup(ok_handler([]), notifications={"startup": False})
    assert nm2.notify_system("startup", "Up", "x", NOW) == []

def test_telegram_disabled_queues_nothing_but_audits():
    st, cfg, clk, w, nm = setup(ok_handler([]), telegram_enabled=False)
    assert nm.notify_signal(payload(), NOW, NOW + pd.Timedelta(minutes=30)) == [] and st.pending_notifications() == []
