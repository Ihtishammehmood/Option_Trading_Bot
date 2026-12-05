"""The risk-card renderer: it renders what Session B produces, and nothing when it cannot."""

import configparser
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

import conftest  # noqa: F401  (stubs settings and the clock)
from alerts.risk_cards import RiskCards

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

    def float(self, s, k):
        return float(self._g(s, k))

    def str(self, s, k):
        return str(self._g(s, k))


def labels():
    return json.load(open(os.path.join(BOT, "config", "templates", "labels.json"), encoding="utf-8"))


def cards(path=None, **over):
    o = {("risk_cards", k): v for k, v in over.items()}
    if path is not None:
        o[("risk_cards", "path")] = path
    return RiskCards(Cfg(o), base_dir=BOT)


def write(payload, built_hours_ago=1.0):
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    if built_hours_ago is not None and "_meta" not in payload:
        when = datetime.now(timezone.utc) - timedelta(hours=built_hours_ago)
        payload["_meta"] = {"built": when.strftime("%Y-%m-%dT%H:%M:%SZ")}
    json.dump(payload, tmp)
    tmp.close()
    return tmp.name


GOOD = {"strategies": [
    {"id": 17, "name": "Hourly trendline break", "trades": 84, "win_rate": 0.31,
     "mean_pct": -4.2, "worst_pct": -61.0, "grade": "C", "status": "live"},
    {"id": 26, "name": "Squeeze release", "trades": 40, "win_rate": 0.45,
     "mean_pct": 1.1, "worst_pct": -22.0, "grade": "A", "status": "shadow"},
]}


# ------------------------------------------------------------------------------------------- the config
def test_the_config_points_inside_bot():
    """The server deploys bot/ and nothing else, so the file has to live there."""
    c = Cfg()
    assert c.str("risk_cards", "path") == "config/risk_cards.json"
    assert c.bool("risk_cards", "enabled") is True
    assert c.float("risk_cards", "max_age_hours") == 72


def test_the_path_resolves_inside_bot_not_the_repository_root():
    """A path under review/ could never resolve on the server - that is what the first version got wrong."""
    r = cards()
    resolved = r.path.replace("\\", "/")
    assert resolved.endswith("bot/config/risk_cards.json"), resolved
    assert "review/" not in resolved


def test_the_missing_file_message_names_the_exporter():
    """Whoever reads the log should be told how to fix it, not just that it is absent."""
    _rows, _meta, problem = cards(path="config/not_there.json").load()
    assert "export_risk_cards.py" in problem


# --------------------------------------------------------------------------------------- the happy path
def test_a_good_file_renders_one_block_per_strategy():
    path = write(dict(GOOD))
    try:
        text = cards(path=path).render(labels(), "en")
        assert "Hourly trendline break" in text and "Squeeze release" in text
        assert "31%" in text and "-4.2%" in text and "-61.0%" in text
        assert "grade C" in text and "grade A" in text
        assert "live" in text and "shadow" in text
    finally:
        os.unlink(path)


def test_the_best_grade_comes_first():
    path = write(dict(GOOD))
    try:
        text = cards(path=path).render(labels(), "en")
        assert text.index("Squeeze release") < text.index("Hourly trendline break")
    finally:
        os.unlink(path)


def test_it_renders_in_arabic_too():
    path = write(dict(GOOD))
    try:
        text = cards(path=path).render(labels(), "ar")
        assert "\u0627\u0644\u062a\u0642\u064a\u064a\u0645" in text    # "grade" in Arabic
        assert "Hourly trendline break" in text                              # names are not translated
    finally:
        os.unlink(path)


def test_a_win_rate_given_as_a_percentage_is_not_doubled():
    path = write({"strategies": [{"id": 1, "win_rate": 31.0, "grade": "C"}]})
    try:
        text = cards(path=path).render(labels(), "en")
        assert "31%" in text and "3100" not in text
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------- everything that can go wrong
def test_a_missing_file_renders_nothing_and_names_the_path():
    r = cards(path="definitely/not/here.json")
    rows, _meta, problem = r.load()
    assert rows == [] and "no file at" in problem
    assert r.render(labels(), "en") == ""


def test_malformed_json_renders_nothing():
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    tmp.write("{not json")
    tmp.close()
    try:
        rows, _meta, problem = cards(path=tmp.name).load()
        assert rows == [] and "unreadable" in problem
    finally:
        os.unlink(tmp.name)


def test_a_file_without_a_strategies_list_renders_nothing():
    path = write({"something_else": []})
    try:
        rows, _meta, problem = cards(path=path).load()
        assert rows == [] and "strategies" in problem
    finally:
        os.unlink(path)


def test_a_stale_file_renders_nothing():
    """A card that reads as current and is not is worse than no card."""
    path = write(dict(GOOD), built_hours_ago=200.0)
    try:
        rows, _meta, problem = cards(path=path).load()
        assert rows == [] and "stale" in problem
    finally:
        os.unlink(path)


def test_rows_without_an_id_are_dropped_not_rendered_blank():
    path = write({"strategies": [{"name": "nameless"}, GOOD["strategies"][0]]})
    try:
        rows, _meta, problem = cards(path=path).load()
        assert problem is None and len(rows) == 1
    finally:
        os.unlink(path)


def test_missing_numbers_render_as_n_a_not_zero():
    """A blank is honest; a 0.0% win rate would be a lie."""
    path = write({"strategies": [{"id": 9, "grade": "B"}]})
    try:
        text = cards(path=path).render(labels(), "en")
        assert "n/a" in text and "0.0%" not in text
    finally:
        os.unlink(path)


def test_switched_off_renders_nothing():
    path = write(dict(GOOD))
    try:
        assert cards(path=path, enabled="false").render(labels(), "en") == ""
    finally:
        os.unlink(path)


def test_the_bot_never_computes_the_numbers_itself():
    src = open(os.path.join(BOT, "alerts", "risk_cards.py"), encoding="utf-8").read()
    for forbidden in ("SELECT", "store", "signals"):
        assert forbidden not in src, forbidden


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
