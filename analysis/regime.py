"""Market regime from SPY, QQQ and VIX: TREND_UP, TREND_DOWN, RANGE or EXPANSION, plus the market bias used by the
direction gate and the scoring. The strategy file names the regimes but gives no rules, so every number is in the
[regime] section of bot.cfg."""

import logging
from dataclasses import dataclass

from analysis.indicators import adx, ema, last, pct_return, sma

logger = logging.getLogger("regime")


@dataclass
class Regime:
    label: str
    bias: int
    vix: float
    vix_vs_avg: float
    vix_change: float
    spy_change: float
    returns: dict
    note: str


class RegimeClassifier:
    def __init__(self, cfg):
        self.ema_n = cfg.int("regime", "trend_ema")
        self.sma_n = cfg.int("regime", "trend_sma")
        self.adx_max = cfg.float("regime", "adx_range_max")
        self.vix_sma = cfg.int("regime", "vix_sma")
        self.vix_exp = cfg.float("regime", "vix_expansion_pct")
        self.vix_jump = cfg.float("regime", "vix_intraday_jump_pct")
        self.rs_lookback = cfg.int("indicators", "rs_lookback")
        self.adx_n = cfg.int("indicators", "adx_period")

    def _trend(self, bars, ib, symbol):
        daily = bars.get(symbol, "1d")
        if len(daily) < self.sma_n + 5:
            return 0, None, None
        price = ib.last_price(symbol) or float(daily["close"].iloc[-1])
        e = last(ema(daily["close"], self.ema_n))
        s = last(sma(daily["close"], self.sma_n))
        prev_close = float(daily["close"].iloc[-1])
        change = (price / prev_close - 1.0) * 100.0 if prev_close else 0.0
        if price > e > s:
            return 1, change, daily
        if price < e < s:
            return -1, change, daily
        return 0, change, daily

    def classify(self, bars, ib):
        spy_t, spy_chg, spy_daily = self._trend(bars, ib, "SPY")
        qqq_t, qqq_chg, _ = self._trend(bars, ib, "QQQ")
        returns = {}
        for sym in ("SPY", "QQQ"):
            daily = bars.get(sym, "1d", include_forming=True)
            value = pct_return(daily["close"], self.rs_lookback) if len(daily) else None
            if value is not None:
                returns[sym] = value
        vix_daily = bars.get("VIX", "1d")
        vix = ib.last_price("VIX")
        vix_avg = last(sma(vix_daily["close"], self.vix_sma)) if len(vix_daily) else None
        vix_prev = float(vix_daily["close"].iloc[-1]) if len(vix_daily) else None
        vix_vs_avg = (vix / vix_avg - 1.0) if (vix and vix_avg) else 0.0
        vix_change = (vix / vix_prev - 1.0) if (vix and vix_prev) else 0.0
        adx_now = None
        if spy_daily is not None and len(spy_daily) > 30:
            adx_now = last(adx(spy_daily, self.adx_n)[0])
        if vix_vs_avg >= self.vix_exp or vix_change >= self.vix_jump:
            label = "EXPANSION"
            bias = 1 if (spy_chg or 0) > 0 else -1
        elif spy_t == 1 and qqq_t == 1:
            label, bias = "TREND_UP", 1
        elif spy_t == -1 and qqq_t == -1:
            label, bias = "TREND_DOWN", -1
        elif adx_now is not None and adx_now < self.adx_max:
            label, bias = "RANGE", 0
        else:
            label = "MIXED"
            bias = spy_t if spy_t == qqq_t else 0
        note = "SPY %s%.2f%%, QQQ %s%.2f%%, VIX %.2f (%+.0f%% vs avg, %+.1f%% today), ADX %s" % (
            "+" if (spy_chg or 0) >= 0 else "", spy_chg or 0, "+" if (qqq_chg or 0) >= 0 else "", qqq_chg or 0,
            vix or 0, vix_vs_avg * 100, vix_change * 100, ("%.0f" % adx_now) if adx_now else "n/a")
        return Regime(label=label, bias=bias, vix=vix or 0.0, vix_vs_avg=vix_vs_avg, vix_change=vix_change,
                      spy_change=spy_chg or 0.0, returns=returns, note=note)
