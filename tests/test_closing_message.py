"""Stage 1.3 - every TARGET2 close must send its message.

October defect: one signal reached target 2, logged both transitions and closed, and no target-2 message was
ever sent. `Telegram.send()` logs a failure and returns None, so the follow-up vanished while the close was
already committed. The retry is driven by the `messages` table, so it survives a restart and never doubles up.
"""

import asyncio

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.state import CLOSING_MESSAGE, SignalManager


class FakeTelegram:
    """Fails the first `fail_times` sends, as a flood-control or network error does."""

    def __init__(self, store, fail_times=0):
        self.store = store
        self.fail_times = fail_times
        self.sent = []

    async def send(self, channel, kind, text, signal_id=None, photo=None, reply_to=None):
        if self.fail_times > 0:
            self.fail_times -= 1
            return None                                   # exactly what the real client does on failure
        self.sent.append((signal_id, kind))
        self.store.messages.append({"signal_id": signal_id, "kind": kind})
        return "42"


class FakeStore:
    def __init__(self, signals=None):
        self.signals = list(signals or [])
        self.messages = []

    def query(self, sql, params=()):
        if "FROM messages" in sql:
            sid, kinds = params[0], set(params[1:])
            return [{"1": 1} for m in self.messages if m["signal_id"] == sid and m["kind"] in kinds]
        if "FROM signals" in sql:
            since, outcomes = params[0], set(params[1:])
            return [dict(s) for s in self.signals
                    if s.get("state") == "CLOSED" and (s.get("closed_ts") or 0) >= since
                    and s.get("outcome") in outcomes]
        return []

    def execute(self, sql, params=()):
        pass


class FakeFormatter:
    labels = {"right": {"CALL": {"en": "call", "ar": "call"}, "PUT": {"en": "put", "ar": "put"}},
              "cross": {"CALL": {"en": "above", "ar": "above", "back_en": "below", "back_ar": "below"},
                        "PUT": {"en": "below", "ar": "below", "back_en": "above", "back_ar": "above"}},
              "stop_tf": {"15m": {"en": "15m", "ar": "15m"}, "5m": {"en": "5m", "ar": "5m"}}}

    def render(self, template, values):
        return "%s %s" % (template, values["symbol"])


def signal(sid="AAPL_CALL_1", outcome="TARGET", closed_ts=1000, t1_ts=900):
    return {"id": sid, "kind": "ENTRY", "state": "CLOSED", "outcome": outcome, "closed_ts": closed_ts,
            "symbol": "AAPL", "direction": "CALL", "channel": "main", "message_id": "7", "trade_type": "swing",
            "trigger_level": 250.0, "invalidation": 245.0, "target1": 255.0, "target2": 260.0,
            "valid_until": 1200, "created_ts": 600, "time_stop_bars": 8, "t1_ts": t1_ts,
            "option_mid_at_alert": 2.0, "last_opt_mid": 3.0, "opt_stop": None,
            "opt_target1": None, "opt_target2": None, "expiration": "20261203",
            "opt_entry": 2.0, "premium_stop_pct": 0.4,
            "last_opt_bid": 3.0}


def manager(store, tg):
    m = SignalManager.__new__(SignalManager)              # no config file, no database, no network
    m.store = store
    m.tg = tg
    m.fmt = FakeFormatter()
    m.stop_tf = "15m"
    m.zero_dte_stop_tf = "5m"
    m.trigger_tf = "5m"
    return m


def run(coro):
    return asyncio.run(coro)


def test_a_target_close_without_a_message_is_resent():
    store = FakeStore([signal()])
    tg = FakeTelegram(store)
    run(manager(store, tg)._resend_missing(now_ts=2000))
    assert tg.sent == [("AAPL_CALL_1", "target2")], tg.sent


def test_a_target_close_that_already_messaged_is_not_resent():
    store = FakeStore([signal()])
    store.messages.append({"signal_id": "AAPL_CALL_1", "kind": "target2"})
    tg = FakeTelegram(store)
    run(manager(store, tg)._resend_missing(now_ts=2000))
    assert tg.sent == []


def test_the_retry_repeats_until_it_gets_through_and_then_stops():
    """The whole point: a failed send is retried on the next cycle, and exactly once more."""
    store = FakeStore([signal()])
    tg = FakeTelegram(store, fail_times=1)
    m = manager(store, tg)
    run(m._resend_missing(now_ts=2000))          # first cycle: send fails, no message row written
    assert tg.sent == []
    run(m._resend_missing(now_ts=2060))          # second cycle: delivered
    assert tg.sent == [("AAPL_CALL_1", "target2")]
    run(m._resend_missing(now_ts=2120))          # third cycle: the row stops it
    assert tg.sent == [("AAPL_CALL_1", "target2")], "must not send twice"


def test_every_closing_outcome_is_covered():
    """A close that owes the reader a message must have one, not only target 2."""
    for outcome, (template, _accepted) in sorted(CLOSING_MESSAGE.items()):
        store = FakeStore([signal(sid=outcome, outcome=outcome)])
        tg = FakeTelegram(store)
        run(manager(store, tg)._resend_missing(now_ts=2000))
        assert tg.sent == [(outcome, template.replace("followup_", ""))], (outcome, tg.sent)


def test_target_is_in_the_map():
    assert CLOSING_MESSAGE["TARGET"][0] == "followup_target2"


def test_a_stop_message_counts_as_a_delivered_invalidation():
    """The contract-stop path replies "stop", not "invalidated". Treating only one kind as proof of delivery
    would have re-sent 258 October messages that did go out."""
    for kind in ("invalidated", "stop"):
        for outcome in ("INVALIDATED", "INVALIDATED_AFTER_T1"):
            store = FakeStore([signal(sid=outcome, outcome=outcome)])
            store.messages.append({"signal_id": outcome, "kind": kind})
            tg = FakeTelegram(store)
            run(manager(store, tg)._resend_missing(now_ts=2000))
            assert tg.sent == [], (outcome, kind, tg.sent)


def test_a_stopped_contract_is_resent_with_the_stop_wording():
    sig = signal(outcome="INVALIDATED_AFTER_T1")
    sig["opt_stop"] = 1.50
    sig["opt_target1"], sig["opt_target2"] = 2.60, 3.20
    sig["triggered_ts"] = 800
    store = FakeStore([sig])
    tg = FakeTelegram(store)
    run(manager(store, tg)._resend_missing(now_ts=2000))
    assert tg.sent == [("AAPL_CALL_1", "stop")], tg.sent


def test_expiry_outcomes_are_not_retried():
    """EXPIRY / T1_THEN_EXPIRY send nothing today; the sweep repairs lost messages, it does not add new ones."""
    for outcome in ("EXPIRY", "T1_THEN_EXPIRY"):
        store = FakeStore([signal(sid=outcome, outcome=outcome)])
        tg = FakeTelegram(store)
        run(manager(store, tg)._resend_missing(now_ts=2000))
        assert tg.sent == [], outcome


def test_closes_older_than_the_lookback_are_left_alone():
    store = FakeStore([signal(closed_ts=1000)])
    tg = FakeTelegram(store)
    run(manager(store, tg)._resend_missing(now_ts=1000 + 25 * 3600))
    assert tg.sent == []


def test_an_open_signal_is_never_resent():
    sig = signal()
    sig["state"] = "ACTIVE"
    store = FakeStore([sig])
    tg = FakeTelegram(store)
    run(manager(store, tg)._resend_missing(now_ts=2000))
    assert tg.sent == []


def test_follow_returns_none_when_the_send_fails():
    store = FakeStore([])
    tg = FakeTelegram(store, fail_times=1)
    m = manager(store, tg)
    assert run(m._follow(signal(), "followup_target2", {"opt_mid": "3.00", "opt_change": "+50%"})) is None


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
