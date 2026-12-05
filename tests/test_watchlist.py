"""The v2.7 active universe and VIX context-only behavior."""

import configparser
import os

import conftest  # noqa: F401

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WANTED_COMPANIES = [
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMD", "AVGO", "MU", "CRM", "CRWD", "META", "MSTR", "PLTR", "AMZN",
    "INTC", "TSLA",
]
EXCLUDED = ["NOW", "MRVL", "SNDK", "IBM", "LLY", "QCOM", "ORCL", "NDX"]


def cfg():
    parser = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    parser.read(os.path.join(BOT, "config", "bot.cfg"), encoding="utf-8")
    return parser


def listed(section, key):
    return [value.strip().upper() for value in cfg().get(section, key).replace("\n", " ").split(",")
            if value.strip()]


def test_active_equities_etfs_and_index_match_v27_allowlist():
    assert listed("watchlist", "companies") == WANTED_COMPANIES
    assert listed("watchlist", "etfs") == ["SPY", "QQQ"]
    assert listed("watchlist", "indexes") == ["SPX"]
    assert listed("watchlist", "context") == ["VIX"]


def test_removed_and_excluded_symbols_are_not_in_active_universe():
    active = set(
        listed("watchlist", "companies")
        + listed("watchlist", "etfs")
        + listed("watchlist", "indexes")
        + listed("watchlist", "context")
    )
    assert active == set(WANTED_COMPANIES) | {"SPY", "QQQ", "SPX", "VIX"}
    assert not active.intersection(EXCLUDED)


def test_vix_is_context_only_and_the_universe_has_no_ndx():
    from core.universe import Universe

    class Config:
        def list(self, section, key):
            return listed(section, key)

        def str(self, section, key):
            return cfg().get(section, key)

        def has(self, section, key):
            return cfg().has_option(section, key)

    universe = Universe(Config())

    assert len(universe.symbols) == 19
    assert universe.symbols["VIX"].alerts is False
    assert universe.symbols["VIX"].option_roots == []
    assert "VIX" not in universe.alert_symbols()
    assert "NDX" not in universe.symbols


def test_ticker_validation_accepts_only_canonical_alert_symbols():
    from core.universe import Universe

    class Config:
        def list(self, section, key):
            return listed(section, key)

        def str(self, section, key):
            return cfg().get(section, key)

        def has(self, section, key):
            return cfg().has_option(section, key)

    universe = Universe(Config())

    assert universe.validate_alert_symbol("QQQ") == (True, None)
    assert universe.validate_alert_symbol("OOO") == (False, "TICKER_NOT_IN_ALLOWLIST")
    assert universe.validate_alert_symbol("qqq") == (False, "TICKER_NOT_IN_ALLOWLIST")
    assert universe.validate_alert_symbol("VIX") == (False, "TICKER_CONTEXT_ONLY")
    assert universe.validate_alert_symbol("NOW") == (False, "TICKER_NOT_IN_ALLOWLIST")


def test_candidate_with_invalid_ticker_is_not_persisted():
    from core.universe import Universe
    from signals.pipeline import Pipeline

    class Config:
        def list(self, section, key):
            return listed(section, key)

        def str(self, section, key):
            return cfg().get(section, key)

        def has(self, section, key):
            return cfg().has_option(section, key)

    class Store:
        def __init__(self):
            self.rows = []

        def add_candidate(self, row):
            self.rows.append(row)

    pipeline = Pipeline.__new__(Pipeline)
    pipeline.universe = Universe(Config())
    pipeline.store = Store()
    candidate = {
        "symbol": "OOO",
        "direction": "CALL",
        "engine": "E1",
        "setup_tf": "15m",
        "level": 100.0,
        "score": 80.0,
        "grade": "A",
        "decision": "SENT",
        "reasons": [],
        "axes": {},
        "contract": None,
        "gates": [],
    }

    pipeline._record(candidate)

    assert pipeline.store.rows == []


def test_every_alerting_symbol_has_a_sector():
    parser = cfg()
    alert_symbols = listed("watchlist", "companies") + listed("watchlist", "indexes") + listed("watchlist", "etfs")
    for symbol in alert_symbols:
        assert parser.has_option("sectors", symbol), symbol
