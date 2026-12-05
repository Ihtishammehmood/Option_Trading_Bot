"""Strategy 7b: cash-secured puts as a shadow strategy on the forward-test channel.

Rules from p2_shelf.md section 9 variant b: PUT, delta 0.25-0.30, 30-45 DTE, IV rank strictly above 50,
Bader's 15 names, buy back at 50% of the credit or hold to expiry, and on assignment close the shares at the
next open. Nothing here may reach a subscriber channel.
"""

import asyncio
import configparser
import json
import os

import conftest  # noqa: F401  (stubs settings and the clock)
from datetime import datetime  # noqa: E402
from signals.sell_puts import KIND, SellPuts

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Cfg:
    def __init__(self, over=None):
        self.p = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
        self.p.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
        self.over = over or {}

    def _g(self, s, k):
        return self.over.get((s, k), self.p.get(s, k))

    def bool(self, s, k):
        return str(self._g(s, k)).strip().lower() in ("1", "true", "yes", "on")

    def int(self, s, k):
        return int(float(self._g(s, k)))

    def float(self, s, k):
        return float(self._g(s, k))

    def str(self, s, k):
        return str(self._g(s, k))

    def list(self, s, k):
        return [x.strip() for x in str(self._g(s, k)).replace("\n", " ").split(",") if x.strip()]


class Gates:
    def __init__(self, reject=(), soft=()):
        self.reject, self.soft = set(reject), set(soft)

    def contract(self, row, direction, trade_type, band, ib_price):
        if row["key"] in self.reject:
            return False, False, []
        return True, row["key"] in self.soft, []


class Tg:
    def __init__(self, chats=None):
        self.chats = chats if chats is not None else {"forward_test": "-100999"}
        self.sent = []

    async def send(self, channel, kind, text, signal_id=None, **kw):
        self.sent.append((channel, kind, signal_id, text))
        return "7"


class Fmt:
    labels = {}

    def render(self, template, values):
        return "%s|%s" % (template, json.dumps(values, sort_keys=True))


class Store:
    def __init__(self):
        self.rows = []
        self.sql = []

    def query(self, sql, params=()):
        self.sql.append((sql, params))
        if "COUNT(*)" in sql:
            sym = params[1]
            return [{"n": sum(1 for r in self.rows if r.get("symbol") == sym
                              and r.get("state") in ("SENT", "ACTIVE"))}]
        return [r for r in self.rows if r.get("kind") == KIND and r.get("state") in ("SENT", "ACTIVE")]

    def execute(self, sql, params=()):
        self.sql.append((sql, params))

    def log_state(self, *a):
        pass


class Chain:
    def __init__(self, chain=None, quote=None):
        self.chain = chain or {}
        self._quote = quote

    async def fetch(self, root, max_dte):
        return self.chain, []

    async def quote(self, root, expiration, strike, right):
        return self._quote


class IVR:
    def __init__(self, value):
        self.value = value

    def rank(self, symbol, current):
        return self.value


class Universe:
    symbols = {}


def put(key, dte, delta, strike=100.0, bid=2.00, ask=2.10, iv=0.4, under=105.0):
    return {"key": key, "right": "P", "dte": dte, "delta": -abs(delta), "strike": strike,
            "bid": bid, "ask": ask, "iv": iv, "underlying": under,
            "open_interest": 5000, "volume": 400}


def strat(chain=None, iv=60, gates=None, tg=None, store=None, over=None, quote=None):
    return SellPuts(Cfg(over), store or Store(), Chain(chain, quote), gates or Gates(), IVR(iv),
                    tg or Tg(), Fmt(), Universe())


# ----------------------------------------------------------------------------------- the declared rules
def test_the_config_matches_the_declared_variant_b():
    c = Cfg()
    assert c.float("strategy_7b", "min_delta") == 0.25
    assert c.float("strategy_7b", "max_delta") == 0.30
    assert c.int("strategy_7b", "min_dte") == 30
    assert c.int("strategy_7b", "max_dte") == 45
    assert c.float("strategy_7b", "min_iv_rank") == 50
    assert c.float("strategy_7b", "take_profit_fraction") == 0.50
    assert c.str("strategy_7b", "channel") == "forward_test"
    assert len(c.list("strategy_7b", "symbols")) == 15


def test_iv_rank_must_be_STRICTLY_above_fifty():
    """Declared as 'IV rank > 50', so exactly 50 does not qualify."""
    chain = {"a": put("a", 35, 0.27)}
    assert strat(chain, iv=50).pick(chain, 50) [0] is None
    assert strat(chain, iv=51).pick(chain, 51)[0] is not None


def test_no_iv_rank_means_no_trade():
    chain = {"a": put("a", 35, 0.27)}
    row, reason = strat(chain, iv=None).pick(chain, None)
    assert row is None and "no IV rank" in reason


def test_delta_and_dte_bands_are_respected():
    cases = {"too_shallow": put("too_shallow", 35, 0.20), "too_deep": put("too_deep", 35, 0.40),
             "too_near": put("too_near", 20, 0.27), "too_far": put("too_far", 60, 0.27),
             "good": put("good", 35, 0.27)}
    row, _r = strat(cases).pick(cases, 60)
    assert row is not None and row["key"] == "good"


def test_the_edges_of_both_bands_are_inclusive():
    for key, dte, delta in (("lo_d", 35, 0.25), ("hi_d", 35, 0.30), ("lo_t", 30, 0.27), ("hi_t", 45, 0.27)):
        chain = {key: put(key, dte, delta)}
        assert strat(chain).pick(chain, 60)[0] is not None, key


def test_calls_are_never_selected():
    chain = {"c": dict(put("c", 35, 0.27), right="C")}
    row, reason = strat(chain).pick(chain, 60)
    assert row is None and "no put" in reason


def test_a_gated_contract_is_rejected_and_a_soft_one_too():
    chain = {"a": put("a", 35, 0.27), "b": put("b", 36, 0.28)}
    row, reason = strat(chain, gates=Gates(reject=["a"], soft=["b"])).pick(chain, 60)
    assert row is None and "none passed the contract gates" in reason


def test_the_widest_yield_on_cash_wins():
    """The strategy is paid on credit relative to the cash it ties up, so that is the ranking."""
    chain = {"thin": put("thin", 35, 0.27, strike=100.0, bid=1.00),
             "fat": put("fat", 35, 0.27, strike=100.0, bid=3.00)}
    row, _r = strat(chain).pick(chain, 60)
    assert row["key"] == "fat"


# --------------------------------------------------------------------------------------- the alert
def test_the_alert_values_are_right():
    st = strat()
    v = st.values_for("AAPL", put("a", 35, 0.27, strike=200.0, bid=3.00), 61.0)
    assert v["cash"] == "20000"                 # strike x 100
    assert v["credit_total"] == "300"           # credit x 100
    assert v["yield_pct"] == "1.50"             # 3.00 / 200
    assert v["take_profit"] == "1.50"           # 50% of the credit
    assert v["breakeven"] == "197.00"           # strike - credit
    assert v["iv_rank"] == "61"


def test_it_posts_only_to_the_forward_test_channel():
    chain = {"a": put("a", 35, 0.27)}
    tg = Tg()
    st = strat(chain, tg=tg)
    opened = asyncio.run(st.scan(datetime(2026, 11, 10, 10, 30, tzinfo=conftest.ET)))
    assert len(opened) == 15                    # one per symbol, same fake chain
    assert {c[0] for c in tg.sent} == {"forward_test"}
    assert all(c[1] == "sell_put_alert" for c in tg.sent)


def test_with_no_chat_id_it_logs_instead_of_sending():
    """Explicitly NOT the outbox: an outbox full of shadow alerts is noise that looks like output."""
    chain = {"a": put("a", 35, 0.27)}
    tg = Tg(chats={"forward_test": ""})
    st = strat(chain, tg=tg)
    asyncio.run(st.scan(datetime(2026, 11, 10, 10, 30, tzinfo=conftest.ET)))
    assert tg.sent == []


def test_rows_are_stored_under_a_kind_the_live_machine_ignores():
    """SignalManager.open_signals selects kind='ENTRY', so these can never be acted on by it."""
    chain = {"a": put("a", 35, 0.27)}
    store = Store()
    st = strat(chain, store=store)
    asyncio.run(st.scan(datetime(2026, 11, 10, 10, 30, tzinfo=conftest.ET)))
    inserts = [p for sql, p in store.sql if "INSERT" in sql]
    assert inserts and all(KIND in p for p in inserts)
    assert KIND != "ENTRY"
    live = open(os.path.join(BOT, "signals", "state.py"), encoding="utf-8").read()
    assert "kind='ENTRY'" in live


def test_one_open_position_per_symbol():
    chain = {"a": put("a", 35, 0.27)}
    store = Store()
    store.rows = [{"symbol": s, "state": "SENT", "kind": KIND}
                  for s in Cfg().list("strategy_7b", "symbols")]
    st = strat(chain, store=store)
    assert asyncio.run(st.scan(datetime(2026, 11, 10, 10, 30, tzinfo=conftest.ET))) == []


# ------------------------------------------------------------------------------------------ the exits
def open_row(strike=100.0, credit=2.00, expiration="20261212"):
    return {"id": "AAPL_7B_1", "kind": KIND, "state": "SENT", "symbol": "AAPL", "root": "AAPL",
            "expiration": expiration, "strike": strike, "opt_entry": credit}


def test_it_buys_back_at_fifty_percent_of_the_credit():
    store = Store()
    store.rows = [open_row(credit=2.00)]
    tg = Tg()
    st = strat(store=store, tg=tg, quote={"ask": 1.00, "underlying": 105.0})
    closed = asyncio.run(st.update(datetime(2026, 11, 10, 11, 0, tzinfo=conftest.ET)))
    assert closed == ["AAPL_7B_1"]
    assert tg.sent[-1][1] == "followup_sell_closed"
    assert '"net_pct": "+50"' in tg.sent[-1][3]


def test_it_holds_while_the_buy_back_is_above_the_target():
    store = Store()
    store.rows = [open_row(credit=2.00)]
    st = strat(store=store, quote={"ask": 1.50, "underlying": 105.0})
    assert asyncio.run(st.update(datetime(2026, 11, 10, 11, 0, tzinfo=conftest.ET))) == []


def test_an_out_of_the_money_expiry_keeps_the_whole_credit():
    store = Store()
    store.rows = [open_row(strike=100.0, credit=2.00, expiration="20261110")]
    tg = Tg()
    st = strat(store=store, tg=tg, quote={"ask": 0.02, "underlying": 120.0})
    asyncio.run(st.update(datetime(2026, 11, 10, 16, 30, tzinfo=conftest.ET)))
    assert tg.sent[-1][1] == "followup_sell_closed"


def test_an_in_the_money_expiry_assigns_and_says_close_at_the_next_open():
    store = Store()
    store.rows = [open_row(strike=100.0, credit=2.00, expiration="20261110")]
    tg = Tg()
    st = strat(store=store, tg=tg, quote={"ask": 5.00, "underlying": 95.0})
    closed = asyncio.run(st.update(datetime(2026, 11, 10, 16, 30, tzinfo=conftest.ET)))
    assert closed == ["AAPL_7B_1"]
    assert tg.sent[-1][1] == "followup_sell_assigned"
    body = open(os.path.join(BOT, "config", "templates", "followup_sell_assigned.txt"),
                encoding="utf-8").read()
    assert "NEXT OPEN" in body.upper()


def test_switched_off_does_nothing_at_all():
    chain = {"a": put("a", 35, 0.27)}
    tg = Tg()
    st = strat(chain, tg=tg, over={("strategy_7b", "enabled"): "false"})
    assert asyncio.run(st.scan(datetime(2026, 11, 10, 10, 30, tzinfo=conftest.ET))) == []
    assert asyncio.run(st.update(datetime(2026, 11, 10, 10, 30, tzinfo=conftest.ET))) == []
    assert tg.sent == []


# ---------------------------------------------------------------------------------- templates and card
def test_the_templates_exist_in_both_languages_and_say_it_is_a_sell():
    d = os.path.join(BOT, "config", "templates")
    alert = open(os.path.join(d, "sell_put_alert.txt"), encoding="utf-8").read()
    assert "SELL" in alert and "{cash}" in alert and "{credit}" in alert
    assert "FORWARD TEST" in alert
    assert "\u0628\u064a\u0639" in alert     # "sell" in Arabic
    for name in ("followup_sell_closed.txt", "followup_sell_assigned.txt"):
        body = open(os.path.join(d, name), encoding="utf-8").read()
        assert "{symbol}" in body and "\u0627\u062e\u062a\u0628\u0627\u0631" in body


def test_every_placeholder_in_the_alert_is_supplied():
    """A missing key renders as the literal "n/a" through Formatter._Safe."""
    import re
    alert = open(os.path.join(BOT, "config", "templates", "sell_put_alert.txt"), encoding="utf-8").read()
    needed = set(re.findall(r"\{(\w+)\}", alert))
    given = set(strat().values_for("AAPL", put("a", 35, 0.27), 60.0))
    assert needed <= given, needed - given


def test_the_risk_card_is_shipped_and_marked_forward_test():
    cards = json.load(open(os.path.join(BOT, "config", "risk_cards.json"), encoding="utf-8"))
    row = next(r for r in cards["strategies"] if str(r["id"]) == "7b")
    assert row["status"] == "forward_test"
    assert row["trades"] == 131 and row["grade"] == "A"
    assert cards["_meta"].get("built")


if __name__ == "__main__":
    import sys
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   %s" % name)
            except AssertionError as exc:
                fails += 1
                print("FAIL %s: %s" % (name, exc))
    print("%d failed" % fails)
    sys.exit(1 if fails else 0)
