"""Phase 2, 2.7 - the contract menu: nine cells, gated, tagged, rendered in both languages."""

import configparser
import json
import os

import conftest  # noqa: F401  (stubs settings and the clock)
from options.menu import BUCKETS, DELTAS, ContractMenu

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cfg():
    p = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    p.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    return p


def labels():
    return json.load(open(os.path.join(BOT, "config", "templates", "labels.json"), encoding="utf-8"))


class FakeGates:
    """Accepts everything unless the contract is on the reject list, so cell dropping can be exercised."""

    def __init__(self, reject_keys=()):
        self.reject = set(reject_keys)
        self.seen = []

    def contract(self, row, direction, trade_type, band, ib_price):
        self.seen.append((row["key"], band))
        if row["key"] in self.reject:
            return False, False, [_Res("liquidity", False, "open interest 3")]
        return True, False, [_Res("liquidity", True, "ok")]


class _Res:
    def __init__(self, name, ok, note):
        self.name, self.ok, self.note = name, ok, note


def menu(gates=None, enabled=True, gap=0.12):
    m = ContractMenu.__new__(ContractMenu)
    m.gates = gates or FakeGates()
    m.enabled = enabled
    m.max_delta_gap = gap
    m.buckets = list(BUCKETS)
    m.deltas = list(DELTAS)
    c = cfg()
    m.tags = {}
    for item in c.get("contract_menu", "risk_tags").replace("\n", " ").split(","):
        key, _, tag = item.partition(":")
        if key.strip():
            m.tags[key.strip()] = tag.strip()
    return m


def row(key, dte, delta, right="C", strike=100.0, bid=1.0, ask=1.1, oi=5000, vol=500):
    return {"key": key, "dte": dte, "delta": delta, "right": right, "strike": strike,
            "bid": bid, "ask": ask, "open_interest": oi, "volume": vol}


def chain(*rows):
    return {r["key"]: r for r in rows}


# ------------------------------------------------------------------------------------------- the grid
def test_nine_cells_when_every_bucket_and_delta_is_available():
    rows = []
    for bucket, dte in (("z", 0), ("w", 3), ("m", 30)):
        for name, d in (("itm", 0.70), ("atm", 0.50), ("otm", 0.30)):
            rows.append(row("%s_%s" % (bucket, name), dte, d))
    cells = menu().build(chain(*rows), "CALL", "swing", 100.0)
    assert len(cells) == 9, [(c["bucket"], c["delta_name"]) for c in cells]
    assert [(c["bucket"], c["delta_name"]) for c in cells][:3] == [
        ("zero_dte", "itm"), ("zero_dte", "atm"), ("zero_dte", "otm")]


def test_a_cell_failing_the_gates_is_dropped():
    rows = [row("keep", 3, 0.50), row("drop", 3, 0.70)]
    g = FakeGates(reject_keys=["drop"])
    cells = menu(g).build(chain(*rows), "CALL", "swing", 100.0)
    names = [(c["bucket"], c["delta_name"]) for c in cells]
    assert ("weekly", "itm") not in names
    assert ("weekly", "atm") in names


def test_a_delta_too_far_from_the_target_does_not_fill_the_cell():
    """Only a 0.50 contract exists, so ITM (0.70) and OTM (0.30) are 0.20 away - beyond the 0.12 gap."""
    cells = menu().build(chain(row("only", 3, 0.50)), "CALL", "swing", 100.0)
    assert [(c["bucket"], c["delta_name"]) for c in cells] == [("weekly", "atm")]


def test_buckets_do_not_overlap():
    """A same-day contract must not also appear as weekly."""
    cells = menu().build(chain(row("z", 0, 0.50)), "CALL", "swing", 100.0)
    assert [c["bucket"] for c in cells] == ["zero_dte"]


def test_puts_use_the_put_side_and_absolute_delta():
    rows = [row("p", 3, -0.50, right="P"), row("c", 3, 0.50, right="C")]
    cells = menu().build(chain(*rows), "PUT", "swing", 100.0)
    assert len(cells) == 1 and cells[0]["row"]["key"] == "p"


def test_rows_without_a_delta_are_ignored():
    bad = row("nodelta", 3, 0.50)
    bad["delta"] = None
    cells = menu().build(chain(bad), "CALL", "swing", 100.0)
    assert cells == []


def test_disabled_returns_nothing_and_touches_no_gate():
    g = FakeGates()
    assert menu(g, enabled=False).build(chain(row("w", 3, 0.50)), "CALL", "swing", 100.0) == []
    assert g.seen == []


def test_the_gate_band_is_the_cell_delta_window_not_the_trade_type():
    """The menu offers deltas the chosen trade type would not consider, so it must gate on its own window."""
    g = FakeGates()
    menu(g).build(chain(row("w", 3, 0.30)), "CALL", "zero_dte", 100.0)
    assert g.seen, "the gates were never called"
    _key, band = g.seen[0]
    assert band[0] == 1 and band[1] == 7            # the weekly bucket, not zero_dte's 0/0
    assert band[2] < 0.30 < band[3]


# ------------------------------------------------------------------------------------------- the tags
def test_the_risk_tags_match_the_agreed_scale():
    m = menu()
    assert m.tag_for("zero_dte", "atm") == "\U0001f534"        # red
    assert m.tag_for("weekly", "atm") == "\U0001f7e0"          # orange
    assert m.tag_for("monthly", "otm") == "\U0001f7e0"         # orange
    assert m.tag_for("monthly", "atm") == "\U0001f7e1"         # yellow
    assert m.tag_for("monthly", "itm") == "\U0001f7e2"         # green


def test_a_cell_specific_tag_beats_the_bucket_default():
    m = menu()
    assert m.tag_for("monthly", "itm") != m.tag_for("monthly", "atm")


# ---------------------------------------------------------------------------------------- rendering
def test_rendering_in_both_languages_mentions_every_cell():
    rows = [row("w_atm", 3, 0.50, strike=250.0), row("m_itm", 30, 0.70, strike=240.0)]
    cells = menu().build(chain(*rows), "CALL", "swing", 100.0)
    for lang in ("en", "ar"):
        text = menu().render(cells, labels(), lang)
        assert text.count("\n") >= len(cells)              # a head line plus one per cell
        assert "250" in text and "240" in text


def test_rendering_nothing_is_an_empty_string_not_a_header():
    """An empty block must leave no orphan heading in the alert."""
    assert menu().render([], labels(), "en") == ""


def test_every_label_exists_in_both_languages():
    lab = labels()
    for key in ("menu_head", "menu_strike", "menu_delta_short", "menu_spread"):
        assert lab[key]["en"].strip() and lab[key]["ar"].strip(), key
    for key, names in (("menu_bucket", [b[0] for b in BUCKETS]), ("menu_delta", [d[0] for d in DELTAS])):
        for n in names:
            assert lab[key][n]["en"].strip() and lab[key][n]["ar"].strip(), (key, n)


def test_the_caption_carries_both_placeholders_exactly_once():
    tpl = open(os.path.join(BOT, "config", "templates", "alert_caption.txt"), encoding="utf-8").read()
    assert tpl.count("{menu_en}") == 1 and tpl.count("{menu_ar}") == 1


def test_send_entry_sets_both_menu_keys_unconditionally():
    """A missing key renders as the literal "n/a" through Formatter._Safe."""
    src = open(os.path.join(BOT, "signals", "pipeline.py"), encoding="utf-8").read()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert 'values["menu_en"]' in code and 'values["menu_ar"]' in code
    i = code.index('values["menu_en"]')
    before = code[:i].rsplit("\n", 3)[-3:]
    assert not any(l.strip().startswith("if ") for l in before), "the keys must not sit behind a conditional"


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
