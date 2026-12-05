"""Symbol master: one record per watched symbol with everything other modules need to know about it."""

import logging
from dataclasses import dataclass, field

logger = logging.getLogger("universe")


@dataclass
class SymbolInfo:
    symbol: str
    kind: str                 # STK, ETF, IND
    ib_exchange: str          # SMART for stocks and ETFs; indexes from [watchlist] index_exchanges
    option_roots: list        # ThetaData option roots; empty for context symbols
    has_volume: bool
    volume_proxy: str         # symbol whose volume inputs feed this instrument (itself when it has volume)
    sector: str
    channel: str              # companies, indexes, none
    alerts: bool              # False for context symbols such as VIX
    late_close: bool          # options trade until 16:15 New York time
    conid: int = 0
    extra: dict = field(default_factory=dict)


def _pairs(items):
    result = {}
    for item in items:
        if ":" in item:
            key, value = item.split(":", 1)
            result[key.strip().upper()] = value.strip().upper()
    return result


class Universe:
    def __init__(self, cfg):
        companies = [s.upper() for s in cfg.list("watchlist", "companies")]
        etfs = [s.upper() for s in cfg.list("watchlist", "etfs")]
        indexes = [s.upper() for s in cfg.list("watchlist", "indexes")]
        context = [s.upper() for s in cfg.list("watchlist", "context")]
        index_roots = _pairs(cfg.list("watchlist", "index_option_roots"))
        exchanges = _pairs(cfg.list("watchlist", "index_exchanges"))
        proxies = _pairs(cfg.list("watchlist", "volume_proxy"))
        late = {s.upper() for s in cfg.list("watchlist", "late_close_roots")}
        index_channel = {s.upper() for s in cfg.list("watchlist", "index_channel_symbols")}
        self.symbols = {}
        for sym in companies:
            self._add(cfg, sym, "STK", "SMART", [sym], True, sym, index_channel, late, True)
        for sym in etfs:
            self._add(cfg, sym, "ETF", "SMART", [sym], True, sym, index_channel, late, True)
        for sym in indexes:
            root = index_roots.get(sym, sym)
            proxy = proxies.get(sym, sym)
            self._add(cfg, sym, "IND", exchanges.get(sym, "CBOE"), [root], False, proxy, index_channel, late, True)
        for sym in context:
            proxy = proxies.get(sym, "SPY")
            self._add(cfg, sym, "IND", exchanges.get(sym, "CBOE"), [], False, proxy, index_channel, late, False)
        logger.info("Universe: %d symbols (%d alerting): %s", len(self.symbols), len(self.alert_symbols()),
                    ", ".join(self.symbols))

    def _add(self, cfg, sym, kind, exchange, roots, has_volume, proxy, index_channel, late, alerts):
        sector = cfg.str("sectors", sym) if cfg.has("sectors", sym) else ("index" if kind != "STK" else "other")
        channel = "indexes" if sym in index_channel else ("companies" if alerts else "none")
        late_close = sym in late or any(root in late for root in roots)
        self.symbols[sym] = SymbolInfo(symbol=sym, kind=kind, ib_exchange=exchange, option_roots=roots,
                                       has_volume=has_volume, volume_proxy=proxy, sector=sector, channel=channel,
                                       alerts=alerts, late_close=late_close)

    def get(self, symbol):
        return self.symbols[symbol]

    def all(self):
        return list(self.symbols.values())

    def alert_symbols(self):
        return [info.symbol for info in self.symbols.values() if info.alerts]

    def validate_alert_symbol(self, symbol):
        """Return (valid, reason) without normalizing an untrusted ticker."""
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            return False, "INVALID_CANONICAL_TICKER"
        info = self.symbols.get(symbol)
        if info is None:
            return False, "TICKER_NOT_IN_ALLOWLIST"
        if not info.alerts:
            return False, "TICKER_CONTEXT_ONLY"
        return True, None

    def option_roots(self):
        roots = []
        for info in self.symbols.values():
            for root in info.option_roots:
                if root not in roots:
                    roots.append(root)
        return roots

    def symbol_for_root(self, root):
        for info in self.symbols.values():
            if root in info.option_roots:
                return info.symbol
        return root
