"""The per-strategy kill switch, after the 9 November 2026 misfire.

One test block per defect, plus the recovery:
  1. mode = warn by default: a message and nothing else
  2. only trades closed at or after `since` are counted
  3. trades with no recorded exit bid are skipped, never estimated
  4. the drawdown is a bounded percentage of capital, not a running sum of percentages
  5. warn mode undoes the misfire: recorded disables cleared, bot.cfg repaired
"""

import asyncio
import configparser
import json
import os
import shutil
import tempfile

from datetime import datetime, timezone

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.strategy_guard import KV_PREFIX, StrategyGuard, parse_since

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Derived, not hardcoded: a hand-typed epoch for this had the YEAR wrong (2025) and quietly put every test
# trade below the floor, which failed nine tests at once.
DEPLOY_TS = datetime(2026, 11, 7, 18, 0, 0, tzinfo=timezone.utc).timestamp()


class Store:
    def __init__(self, rows=None, kv=None):
        self.rows = list(rows or [])
        self.kv = dict(kv or {})

    def query(self, sql, params=()):
        if "FROM kv" in sql:
            like = params[0].rstrip("%")
            return [{"key": k} for k in self.kv if k.startswith(like)]
        floor = params[0] if params else 0
        return [r for r in self.rows if (r.get("closed_ts") or 0) >= floor]

    def kv_get(self, key, default=None):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        if value is None:
            self.kv.pop(key, None)
        else:
            self.kv[key] = value


class Filters:
    def __init__(self, enabled):
        self.enabled = list(enabled)


class Tg:
    def __init__(self):
        self.sent = []

    async def send(self, channel, kind, text, **kw):
        self.sent.append((channel, kind, text))
        return "1"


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


def trade(fid, net_pct, entry=2.00, closed_ts=DEPLOY_TS + 3600):
    """A closed trade with a RECORDED exit bid, so it counts."""
    return {"payload": json.dumps({"detections": [fid]}), "opt_entry": entry,
            "last_opt_bid": entry * (1.0 + net_pct / 100.0), "closed_ts": closed_ts}


def no_bid_trade(fid, net_pct, entry=2.00, closed_ts=DEPLOY_TS + 3600):
    """October's shape: a mid but no bid. Must be skipped, not estimated."""
    return {"payload": json.dumps({"detections": [fid]}), "opt_entry": entry, "last_opt_bid": None,
            "last_opt_mid": entry * (1.0 + net_pct / 100.0), "closed_ts": closed_ts}


def guard(rows=(), enabled=(17,), over=None, cfg_path=None, tg=None, kv=None):
    st = Store(rows, kv)
    f = Filters(enabled)
    g = StrategyGuard(Cfg(over), st, f, tg or Tg(), cfg_path=cfg_path)
    return g, st, f


# ====================================================== 1. mode = warn
def test_warn_is_the_shipped_mode():
    c = Cfg()
    assert c.str("strategy_guard", "mode").strip() == "warn"


def test_warn_mode_messages_and_changes_nothing():
    tg = Tg()
    g, st, f = guard([trade(17, -40.0)] * 20, enabled=(17, 29), tg=tg)
    breached = asyncio.run(g.sweep())
    assert breached == [17], breached
    assert f.enabled == [17, 29], "warn mode must not disable anything"
    assert st.kv == {}, "warn mode must not write a database marker"
    assert tg.sent and "would be disabled" in tg.sent[0][2]
    assert "WARN MODE" in tg.sent[0][2]


def test_disable_mode_still_works_when_asked_for():
    tg = Tg()
    g, st, f = guard([trade(17, -40.0)] * 20, enabled=(17, 29), tg=tg,
                     over={("strategy_guard", "mode"): "disable",
                           ("strategy_guard", "persist_to_cfg"): "false"})
    assert asyncio.run(g.sweep()) == [17]
    assert f.enabled == [29]
    assert st.kv.get("%s17" % KV_PREFIX)
    assert "disabled" in tg.sent[0][2] and "WARN MODE" not in tg.sent[0][2]


def test_an_unknown_mode_is_refused_at_startup():
    try:
        guard(over={("strategy_guard", "mode"): "maybe"})
    except ValueError as exc:
        assert "mode" in str(exc)
    else:
        raise AssertionError("an unknown mode must not be accepted")


# ====================================================== 2. the since floor
def test_the_floor_is_the_deploy_time():
    c = Cfg()
    assert c.str("strategy_guard", "since").strip() == "2026-11-07T18:00:00Z"
    assert abs(parse_since("2026-11-07T18:00:00Z") - DEPLOY_TS) < 1.0


def test_trades_before_the_floor_are_not_counted():
    """THE FIRST DEFECT: October's history was judged by limits meant for the deployed bot."""
    october = [trade(17, -40.0, closed_ts=DEPLOY_TS - 86400 * 20) for _ in range(30)]
    g, _s, _f = guard(october)
    assert g.trades_for(17) == []
    breached, reason, stats = g.check(17)
    assert not breached and stats["n"] == 0


def test_a_trade_exactly_on_the_floor_counts():
    g, _s, _f = guard([trade(17, -5.0, closed_ts=DEPLOY_TS)] * 20)
    assert len(g.trades_for(17)) == 20


def test_an_unreadable_since_applies_no_floor_rather_than_a_random_one():
    g, _s, _f = guard([trade(17, -5.0, closed_ts=1.0)] * 20,
                      over={("strategy_guard", "since"): "not a date"})
    assert g.since == 0.0
    assert len(g.trades_for(17)) == 20


# ====================================================== 3. measured exits only
def test_a_trade_without_a_recorded_bid_is_skipped_not_estimated():
    """THE OTHER HALF OF THE FIRST DEFECT: 29 of 30 exits were estimated from the mid."""
    g, _s, _f = guard([no_bid_trade(17, -40.0)] * 30)
    assert g.trades_for(17) == []
    breached, reason, stats = g.check(17)
    assert not breached
    assert stats["skipped_no_bid"] == 30
    assert "no recorded exit bid" in reason


def test_the_mix_counts_only_the_measured_ones():
    rows = [trade(17, -10.0) for _ in range(16)] + [no_bid_trade(17, -90.0) for _ in range(14)]
    g, _s, _f = guard(rows)
    nets, meta = g.trades_for(17, with_meta=True)
    assert len(nets) == 16 and meta["skipped_no_bid"] == 14
    assert all(abs(v + 10.0) < 1e-6 for v in nets), nets


def test_there_is_no_estimate_path_left():
    src = open(os.path.join(BOT, "signals", "strategy_guard.py"), encoding="utf-8").read()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "assumed_exit_half_spread" not in code
    assert "last_opt_mid" not in code, "the mid must not reach the decision at all"


# ====================================================== 4. a real drawdown
def test_the_drawdown_is_a_bounded_percentage_of_capital():
    """THE SECOND DEFECT: the old version summed percentages, so 30 x -20% gave 600% against a 60% limit."""
    g, _s, _f = guard()
    dd = g.drawdown([-20.0] * 30)
    assert 0.0 < dd < 100.0, dd
    assert abs(dd - 45.4) < 1.0, dd          # (1 - 0.10*0.20)^30 = 0.545


def test_the_drawdown_cannot_exceed_one_hundred_percent_whatever_happens():
    g, _s, _f = guard()
    assert g.drawdown([-100.0] * 500) <= 100.0


def test_the_drawdown_does_not_grow_just_because_there_are_more_winners():
    """The old metric rose with the trade count even on a winning strategy."""
    g, _s, _f = guard()
    assert g.drawdown([+5.0] * 200) == 0.0


def test_a_per_trade_loss_is_floored_at_the_premium():
    """A long option cannot lose more than it cost, so a worse input must not deepen the curve."""
    g, _s, _f = guard()
    assert g.drawdown([-100.0]) == g.drawdown([-400.0])


def test_the_drawdown_finds_the_trough_after_a_peak():
    g, _s, _f = guard()
    assert g.drawdown([+50.0, -50.0]) > g.drawdown([-50.0])


def test_october_would_no_longer_breach_on_the_drawdown_alone():
    """The 21 misfired filters averaged about -13%; on the new metric that warns, it does not scream 600%."""
    g, _s, _f = guard()
    assert g.drawdown([-13.0] * 30) < 40.0


# ====================================================== 5. recovery
def test_warn_mode_clears_recorded_disables_and_re_enables_them():
    kv = {"%s37" % KV_PREFIX: "1|drawdown", "%s38" % KV_PREFIX: "1|drawdown",
          "%s39" % KV_PREFIX: "1|drawdown"}
    g, st, f = guard(enabled=(17,), kv=kv)
    assert st.kv == {}, "the markers must be gone, or a restart re-disables them"
    assert f.enabled == [17, 37, 38, 39]


def test_the_restored_list_comes_from_the_guards_own_table():
    kv = {"%s45" % KV_PREFIX: "1|x", "%s2" % KV_PREFIX: "1|x", "unrelated_key": "x"}
    g, _st, _f = guard(enabled=(17,), kv=kv)
    # recover() already ran in __init__; the reader is what matters here
    assert g.recorded_disables() == []
    g2, _s2, _f2 = guard(enabled=(17,), kv=dict(kv), over={("strategy_guard", "mode"): "disable"})
    assert g2.recorded_disables() == [2, 45], "only this guard's own keys, parsed as ids"


def test_disable_mode_still_reapplies_recorded_disables():
    kv = {"%s17" % KV_PREFIX: "1|drawdown"}
    _g, _st, f = guard(enabled=(17, 29), kv=kv, over={("strategy_guard", "mode"): "disable"})
    assert f.enabled == [29], "in disable mode a restart must not resurrect a killed strategy"


def test_warn_mode_repairs_what_the_guard_wrote_into_bot_cfg():
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "bot.cfg")
        shutil.copy(os.path.join(BOT, "config", "bot.cfg"), path)
        # simulate the misfire's write into two filter sections
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
        hit = []
        section = None
        for i, line in enumerate(lines):
            t = line.strip()
            if t.startswith("["):
                section = t
            elif t.startswith("enabled =") and section in ("[filter.37]", "[filter.38]"):
                lines[i] = "enabled = false  # auto-disabled 2026-11-09 21:30 by the strategy guard\n"
                hit.append(section)
        assert len(hit) == 2, hit
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)

        g, _st, _f = guard(cfg_path=path)
        c = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
        c.read(path, encoding="utf-8")
        assert c.get("filter.37", "enabled").strip() == "true"
        assert c.get("filter.38", "enabled").strip() == "true"
        body = open(path, encoding="utf-8").read()
        assert "auto-disabled 2026-11-09" not in body, "the guard's own marker must be gone"
        # and the deliberate one is untouched
        assert c.get("filter.29", "enabled").strip() == "false"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_leaves_a_clean_config_alone():
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "bot.cfg")
        shutil.copy(os.path.join(BOT, "config", "bot.cfg"), path)
        before = open(path, encoding="utf-8").read()
        g, _st, _f = guard(cfg_path=path)
        assert g.unmark_cfg() == []
        assert open(path, encoding="utf-8").read() == before
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_committed_config_carries_no_guard_marker():
    """Whatever the guard wrote went to the server; git must stay clean or the deploy would re-apply it."""
    import re
    body = open(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8").read()
    marked = [l for l in body.splitlines() if re.match(r"^\s*enabled\s*=", l) and "auto-disabled" in l]
    assert marked == [], marked


def test_only_filter_29_ships_disabled():
    """Everything else must be enabled, so the deploy restores the server's config by overwriting it."""
    c = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    c.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    off = [s for s in c.sections() if s.startswith("filter.")
           and c.get(s, "enabled", fallback="true").strip().lower() == "false"]
    assert off == ["filter.29"], off


# ====================================================== the rest still holds
def test_a_healthy_strategy_is_left_alone():
    g, _s, f = guard([trade(17, +2.0)] * 20)
    breached, reason, _stats = g.check(17)
    assert not breached and "within limits" in reason
    assert asyncio.run(g.sweep()) == []


def test_a_mean_breach_is_still_detected():
    g, _s, _f = guard([trade(17, -20.0)] * 20,
                      over={("strategy_guard", "max_drawdown_pct"): "9999"})
    breached, reason, _stats = g.check(17)
    assert breached and "mean" in reason


def test_too_few_measured_trades_never_breaches():
    g, _s, _f = guard([trade(17, -50.0)] * 3)
    breached, reason, stats = g.check(17)
    assert not breached and "need" in reason and stats["n"] == 3


def test_switched_off_does_nothing():
    g, _s, f = guard([trade(17, -50.0)] * 20, over={("strategy_guard", "enabled"): "false"})
    assert asyncio.run(g.sweep()) == []
    assert f.enabled == [17]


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
