"""Stage 2.5 - the "don't chase" flag: how late an alert is, measured at decision time.

On 563 of October's 715 alerts the price had already passed the trigger level the alert tells the reader to
wait for. `_lateness` is the measurement; `[trigger] late_alert_action` decides what is done about it, and
ships as `off`, so nothing changes until someone switches it on.
"""

import os

import conftest  # noqa: F401  (stubs settings and the clock)
from signals.pipeline import Pipeline

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pipe(late_atr=0.0, action="off"):
    p = Pipeline.__new__(Pipeline)      # no config file, no network, no database
    p.late_atr = late_atr
    p.late_action = action
    return p


def plan(trigger=250.0, atr15=1.0):
    return {"trigger": trigger, "atr15": atr15}


def test_a_call_still_below_its_trigger_is_on_time():
    late, pct, in_atr = pipe()._lateness(249.0, plan(), "CALL")
    assert not late and pct == 0.0 and in_atr == 0.0


def test_a_call_already_past_its_trigger_is_late():
    late, pct, in_atr = pipe()._lateness(252.5, plan(), "CALL")
    assert late
    assert round(pct, 2) == 1.0          # 2.50 on 250.00
    assert round(in_atr, 2) == 2.5       # 2.50 on an ATR of 1.00


def test_a_put_is_late_when_price_is_BELOW_the_trigger():
    late, pct, in_atr = pipe()._lateness(247.5, plan(), "PUT")
    assert late and round(pct, 2) == 1.0 and round(in_atr, 2) == 2.5
    assert not pipe()._lateness(251.0, plan(), "PUT")[0]


def test_exactly_at_the_trigger_is_not_late():
    assert not pipe()._lateness(250.0, plan(), "CALL")[0]
    assert not pipe()._lateness(250.0, plan(), "PUT")[0]


def test_the_atr_threshold_is_respected():
    """late_alert_atr = 0.5 ignores a run-up of less than half an ATR."""
    p = pipe(late_atr=0.5)
    assert not p._lateness(250.25, plan(atr15=1.0), "CALL")[0]      # 0.25 ATR past
    assert p._lateness(251.0, plan(atr15=1.0), "CALL")[0]           # 1.00 ATR past


def test_missing_inputs_never_raise_and_never_claim_lateness():
    for price, pl in ((None, plan()), (250.0, None), (250.0, {}), (0, plan())):
        assert pipe()._lateness(price, pl, "CALL") == (False, 0.0, 0.0), (price, pl)


def test_without_an_atr_any_run_up_counts_as_late():
    late, pct, in_atr = pipe()._lateness(252.5, {"trigger": 250.0}, "CALL")
    assert late and round(pct, 2) == 1.0 and in_atr == 0.0


def test_the_shipped_action_is_off():
    """Back to `off` after the confirmation test: the lateness is recorded, the subscriber sees nothing."""
    import configparser
    cfg = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    cfg.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    assert cfg.get("trigger", "late_alert_action").strip() == "off"


def test_under_off_the_label_is_empty_and_never_the_literal_n_a():
    """The placeholders stay in the template, so `off` must set them to "" - not leave them unset.

    Formatter._Safe renders a missing key as the literal "n/a", which would read "Entry: $2.50n/a".
    """
    class _Safe(dict):
        def __missing__(self, key):
            return "n/a"

    tpl = open(os.path.join(BOT, "config", "templates", "alert_caption.txt"), encoding="utf-8").read()
    values = {"entry": "2.50", "late_note_en": "", "late_note_ar": ""}
    rendered = tpl.format_map(_Safe(values))
    entry_lines = [l for l in rendered.splitlines() if "2.50" in l]
    assert entry_lines, rendered
    for line in entry_lines:
        assert "n/a" not in line, line
        assert line.rstrip().endswith("$2.50"), line


def test_the_label_exists_in_both_languages():
    """A missing key renders as the literal "n/a" through Formatter._Safe, so this must never be absent."""
    import json
    import os
    labels = json.load(open(os.path.join(BOT, "config", "templates", "labels.json"), encoding="utf-8"))
    note = labels["late_note"]
    assert note["en"].strip() and note["ar"].strip()
    assert "don't chase" in note["en"]


def test_the_caption_uses_both_placeholders():
    import os
    tpl = open(os.path.join(BOT, "config", "templates", "alert_caption.txt"), encoding="utf-8").read()
    assert tpl.count("{late_note_en}") == 1 and tpl.count("{late_note_ar}") == 1


def test_the_lateness_is_still_recorded_under_off():
    """`off` hides the label; it must not stop the measurement."""
    src = open(os.path.join(BOT, "signals", "pipeline.py"), encoding="utf-8").read()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "self._lateness(" in code
    assert 'record["reasons"].append("chase:' in code
    i = code.index("self._lateness(")
    j = code.index('record["reasons"].append("chase:')
    assert code[i:j].count("if self.late_action") == 0, "the measurement must not sit behind the action"


def test_send_entry_always_sets_both_keys():
    """Unconditionally, not only when marking - otherwise an on-time alert would read "Entry: $2.50 n/a"."""
    import os
    src = open(os.path.join(BOT, "signals", "pipeline.py"), encoding="utf-8").read()
    block = src[src.index('values["entry"] = fmt_price'):]
    block = block[:block.index("expiry = ")]
    code = "\n".join(l for l in block.splitlines() if not l.lstrip().startswith("#"))
    assert '"late_note_en"' in code and '"late_note_ar"' in code
    assert "if self.late_action ==" not in code, "the keys must not be set inside a conditional"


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
