"""Per-symbol analysis context for one cycle: closed bars, indicator bundles, price and relative volume."""

import logging

import pandas as pd

from analysis.bias import calculate_biases_as_of
from analysis.indicators import Bundle, last
from core.market_calendar import CLOCK

logger = logging.getLogger("context")


class SymbolContext:
    def __init__(self, symbol, info, bars, ib, cfg, cache):
        self.symbol = symbol
        self.info = info
        self.cfg = cfg
        self.daily = bars.get(symbol, "1d")
        self.daily_f = bars.get(symbol, "1d", include_forming=True)
        self.weekly = bars.get(symbol, "1w")
        self.monthly = bars.get(symbol, "1mo")
        self.h1 = bars.get(symbol, "1h")
        self.m15 = bars.get(symbol, "15m")
        self.m5 = bars.get(symbol, "5m")
        self.m1 = bars.get(symbol, "1m")
        self.d = cache.bundle(symbol, "1d", self.daily, cfg)
        self.h1i = cache.bundle(symbol, "1h", self.h1, cfg)
        self.m15i = cache.bundle(symbol, "15m", self.m15, cfg)
        self.m5i = cache.bundle(symbol, "5m", self.m5, cfg)
        tick = ib.last_price(symbol)
        bar_close = float(self.m1["close"].iloc[-1]) if not self.m1.empty else None
        self.price = tick if tick is not None else bar_close
        self.forming_daily = None
        if len(self.daily_f) > len(self.daily):
            row = self.daily_f.iloc[-1]
            self.forming_daily = {"open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"]),
                                  "close": float(self.price if self.price else row["close"]),
                                  "volume": float(row["volume"])}
        proxy = info.volume_proxy if not info.has_volume else symbol
        self.rvol = bars.cumulative_volume_ratio(symbol)
        self.day_fraction = bars.expected_day_fraction(symbol)
        # Volume source for the bar-volume tests: the symbol itself, or its proxy when it has no traded volume
        # (SPX takes the volume of SPY, bar by bar)
        self.vol_d, self.vol_h1i, self.vol_m15i, self.vol_m5 = self.d, self.h1i, self.m15i, self.m5
        self.forming_volume = self.forming_daily["volume"] if self.forming_daily else None
        if proxy != symbol:
            proxy_daily = bars.get(proxy, "1d")
            proxy_daily_f = bars.get(proxy, "1d", include_forming=True)
            self.vol_d = cache.bundle(proxy, "1d", proxy_daily, cfg)
            self.vol_h1i = cache.bundle(proxy, "1h", bars.get(proxy, "1h"), cfg)
            self.vol_m15i = cache.bundle(proxy, "15m", bars.get(proxy, "15m"), cfg)
            self.vol_m5 = bars.get(proxy, "5m")
            self.forming_volume = float(proxy_daily_f["volume"].iloc[-1]) if len(proxy_daily_f) > len(proxy_daily) \
                else None
        # Volume continuity: share of the last three completed 5-minute bars that traded at least the usual volume
        # for their time of day (time-of-day profile), so the normal fade after the open does not count as weakness
        self.vol_continuity = None
        if len(self.vol_m5) >= 3:
            hits = known = 0
            for start, volume in self.vol_m5["volume"].iloc[-3:].items():
                expected = bars.expected_bar_volume(symbol, start, 5)
                if expected:
                    known += 1
                    hits += 1 if volume >= expected else 0
            if known:
                self.vol_continuity = hits / float(known)
        self.atr_d = last(self.d.atr)
        self.atr_h1 = last(self.h1i.atr)
        self.atr_15 = last(self.m15i.atr)
        self.biases = calculate_biases_as_of({
            "1M": self.monthly,
            "1W": self.weekly,
            "1D": self.daily,
            "1H": self.h1,
            "15m": self.m15,
            "5m": self.m5,
        }, CLOCK.now(), bars.calendar)
        self.ok = self.price is not None and len(self.daily) >= 60 and self.atr_d is not None

    def _volume_source(self, bundle, index):
        """Bundle and bar position that hold the volume of `bundle`'s bar: the same bar, or for a symbol without
        traded volume the bar with the same start time on its proxy. (None, None) when the proxy has no such bar."""
        if bundle is self.d:
            source = self.vol_d
        elif bundle is self.h1i:
            source = self.vol_h1i
        else:
            source = bundle
        if source is bundle and bundle is self.m15i:
            source = self.vol_m15i
        if source is bundle:
            return bundle, index
        if bundle.frame.empty or source.frame.empty:
            return None, None
        pos = source.frame.index.get_indexer([bundle.frame.index[index]])[0]
        return (source, int(pos)) if pos >= 0 else (None, None)

    def completed_volume_ratio(self, bundle, index=-1):
        """Volume of one completed bar against its average, taken from the volume source."""
        source, pos = self._volume_source(bundle, index)
        if source is None or source.frame.empty:
            return None
        avg = source.vol_avg.iloc[pos]
        if avg is None or avg != avg or avg <= 0:
            return None
        return float(source.frame["volume"].iloc[pos] / avg)

    def last_volumes(self, bundle, count):
        """Volumes of the last `count` completed bars of `bundle`, oldest first, taken from the volume source.
        None when a bar is missing there."""
        if len(bundle.frame) < count:
            return None
        volumes = []
        for index in range(-count, 0):
            source, pos = self._volume_source(bundle, index)
            if source is None:
                return None
            volumes.append(float(source.frame["volume"].iloc[pos]))
        return volumes

    def forming_volume_ratio(self):
        """Forming daily volume against the time-of-day expectation (relative volume)."""
        return self.rvol


class BundleCache:
    """Indicator bundles are recomputed only when a new bar of their timeframe has closed."""

    def __init__(self):
        self._store = {}

    def bundle(self, symbol, tf, frame, cfg):
        key = (symbol, tf)
        stamp = (len(frame), frame.index[-1] if len(frame) else None)
        cached = self._store.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        if len(frame) == 0:
            frame = pd.DataFrame(columns=["open", "high", "low", "close", "volume"], dtype=float)
        result = Bundle(frame, cfg, tf)
        self._store[key] = (stamp, result)
        return result
