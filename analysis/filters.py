"""The 36 technical filters (1 to 31 and 35 to 39) of the strategy file, as detectors.

The strategy file gives no equations, so each filter uses a standard definition with every number in bot.cfg
([filter.NN]). FILTER_META holds the name, engine, role and the written rule used by the filter definition sheet.

Rules for every filter:
- levels (trendlines, support, resistance, highs, patterns) come from COMPLETED bars only;
- a daily condition met by a completed daily bar is confirmed; the same condition met only by today's forming bar
  (the live price) is PROVISIONAL, which can make a WATCH but never a CONFIRMED alert on its own;
- hourly filters use completed hourly bars only.
Each detection carries a level (for the trigger) and a stop reference (for the invalidation).
"""

import copy
import logging
from dataclasses import dataclass, field, replace

import numpy as np

from analysis import patterns
from analysis.indicators import crossed_above, crossed_below, last

logger = logging.getLogger("filters")

# fid: (name, engine, role, lean, rule)
FILTER_META = {
    1: ("Stocks outperforming indexes", "E1", "bias", "both",
        "Return over {lookback} daily bars is at least {min_excess_pct}% above the stronger of SPY and QQQ (CALL "
        "bias) or at least {min_excess_pct}% below the weaker of the two (PUT bias). Stocks only. The sector "
        "comparison is not doable at this stage."),
    2: ("Daily trendline breakout", "E2", "entry", "CALL",
        "A falling trendline through two daily swing highs is broken by a daily close above it within the last "
        "{max_bars_since} bars, with volume at least {volume_mult}x the 50-day average (time-of-day relative volume "
        "for today's bar)."),
    3: ("Resistance trend breakout", "E2", "entry", "CALL",
        "A sloping resistance line through two hourly swing highs is broken by an hourly close within the last "
        "{max_bars_since} bars, with volume at least {volume_mult}x the hourly average."),
    4: ("Daily upside triangle breakout", "E2", "entry", "CALL",
        "Converging daily lines over {lookback} bars (falling or flat top, rising bottom); close above the top line "
        "with volume at least {volume_mult}x average."),
    5: ("New high breakout", "E2", "entry", "CALL",
        "Close above the highest high of the previous {lookback} daily bars."),
    6: ("Daily upside launch or breakout", "E2", "entry", "CALL",
        "Green daily bar with a range of at least {range_atr_mult}x ATR14, a close at least {close_pos_min} of the "
        "way up the range and above the previous high, volume at least {volume_mult}x average."),
    7: ("Daily resistance breakout", "E2", "entry", "CALL",
        "Close above a horizontal resistance (at least 2 swing-high touches within 0.5 ATR over 120 bars) within the "
        "last {max_bars_since} bars, volume at least {volume_mult}x average."),
    8: ("Second resistance breakout", "E2", "entry", "CALL",
        "After a resistance breakout in the last {recent_breakout_bars} bars, close above the next resistance level."),
    9: ("Excellent breakouts", "E2", "entry", "CALL",
        "At least {min_signals} of filters 2, 4, 5, 7 on the same bar, volume at least {volume_mult}x average and a "
        "close at least {close_pos_min} of the way up the bar's range."),
    10: ("200-day moving average breakout", "E1", "entry", "CALL",
         "Close crosses above SMA200 within the last {max_bars_since} bars."),
    11: ("At lower daily trendline", "E3", "watch", "CALL",
         "Price within {proximity_atr} ATR of a rising daily support line. Watch only, not an entry."),
    12: ("At upper daily trendline", "E3", "watch", "neutral",
         "Price within {proximity_atr} ATR below a daily resistance line (possible resistance or profit taking)."),
    13: ("At daily resistance", "E3", "watch", "neutral",
         "Price within {proximity_atr} ATR below a horizontal daily resistance. Wait for a breakout or rejection."),
    14: ("Upper-trend retest", "E3", "entry", "CALL",
         "A resistance breakout in the last {recent_breakout_bars} bars, then a low within {retest_atr} ATR of the "
         "broken level and a close back above it."),
    15: ("Daily trendline breakdown", "E2", "entry", "PUT",
         "A rising trendline through two daily swing lows is broken by a daily close below it within the last "
         "{max_bars_since} bars, with volume at least {volume_mult}x average."),
    16: ("Daily support breakdown", "E2", "entry", "PUT",
         "Close below a horizontal support (at least 2 swing-low touches) within the last {max_bars_since} bars, "
         "volume at least {volume_mult}x average."),
    17: ("Support-trend breakdown", "E2", "entry", "PUT",
         "A sloping support line through two hourly swing lows is broken by an hourly close within the last "
         "{max_bars_since} bars, volume at least {volume_mult}x the hourly average."),
    18: ("Daily triangle breakdown", "E2", "entry", "PUT",
         "Converging daily lines over {lookback} bars; close below the bottom line with volume at least "
         "{volume_mult}x average."),
    19: ("Daily trend rebound", "E3", "entry", "CALL",
         "A low within {proximity_atr} ATR of rising support (trendline or SMA{sma}) in the last {touch_bars} bars, "
         "then a green bar closing above the previous high."),
    20: ("Cup and handle", "E2", "entry", "CALL",
         "Cup of {cup_bars} bars with depth {min_depth} to {max_depth} and rims within {rim_tolerance}, handle of "
         "{handle_bars} bars retracing at most {handle_max_retrace} of the cup; close above the handle high."),
    21: ("Green stocks with increasing volume", "E4", "entry", "CALL",
         "Green bar with volume above the previous bar and at least {volume_mult}x average."),
    22: ("Rising price and volume", "E4", "entry", "CALL",
         "Close and volume both rise for {bars} consecutive bars."),
    23: ("High daily volume", "E4", "watch", "both",
         "Time-of-day relative volume at least {rvol_min}x. CALL when the price is above the previous close, PUT "
         "when it is below."),
    24: ("High green hourly volume", "E4", "entry", "CALL",
         "Green hourly bar with volume at least {volume_mult}x the 50-bar average."),
    25: ("Daily price compression", "E4", "watch", "neutral",
         "Bollinger width (20, 2) in the lowest {width_pct_max}% of the last 120 bars."),
    26: ("Hourly upside explosion", "E4", "entry", "CALL",
         "Bollinger width in the lowest {width_pct_max}% within the last {squeeze_bars} hourly bars, then a close "
         "above the upper band with volume at least {volume_mult}x average."),
    27: ("Hourly downside explosion", "E4", "entry", "PUT",
         "Bollinger width in the lowest {width_pct_max}% within the last {squeeze_bars} hourly bars, then a close "
         "below the lower band with volume at least {volume_mult}x average."),
    28: ("Hourly rebound (Type A)", "E3", "entry", "CALL",
         "RSI below {rsi_oversold} within the last {oversold_lookback} hourly bars, the last {green_bars} bars green, "
         "and reversal in at least {min_groups} of 4 groups: trend (close above EMA10), momentum (RSI and MACD "
         "histogram rising), volume (last bar volume above average), volatility (close back above the lower band). "
         "Regular session data only."),
    29: ("Hourly bearish reversal (Type A)", "E3", "entry", "PUT",
         "RSI above {rsi_overbought} within the last {overbought_lookback} hourly bars, the last {red_bars} bars "
         "red, and reversal in at least {min_groups} of 4 groups (mirror of filter 28)."),
    30: ("Composite rebound", "E3", "entry", "CALL",
         "Filter 28 fires while the daily low is within {daily_proximity_atr} ATR of daily support, a rising "
         "trendline or SMA50."),
    31: ("Buy after a strong drop", "E3", "entry", "CALL",
         "Uptrend (close above SMA200 and SMA50 above SMA200), a drop of at least {drop_atr_mult} ATR within "
         "{drop_bars} bars, then a green bar. Invalidation at the drop low."),
    35: ("Golden cross", "E1", "entry", "CALL", "SMA50 crosses above SMA200 within the last {max_bars_since} bars."),
    36: ("Death cross", "E1", "entry", "PUT", "SMA50 crosses below SMA200 within the last {max_bars_since} bars."),
    37: ("Fast moving-average bullish cross", "E1", "entry", "CALL",
         "Hourly EMA10 above EMA25 above EMA50, newly aligned within the last {max_bars_since} bars."),
    38: ("Fast moving-average bearish cross", "E1", "entry", "PUT",
         "Hourly EMA10 below EMA25 below EMA50, newly aligned within the last {max_bars_since} bars."),
    39: ("MA20 breakout with RSI above 50", "E1", "entry", "CALL",
         "Close crosses above SMA20 within the last {max_bars_since} bars while RSI is above {rsi_min}."),
}

TECH_FILTER_IDS = sorted(FILTER_META)
# E2 breakout and breakdown entry filters: the ones the volume fallback runs again without their volume floor
E2_BREAKOUTS = frozenset(fid for fid, meta in FILTER_META.items() if meta[1] == "E2" and meta[2] == "entry")
# PUT twins of CALL filters the latest file asks for (p.5: symmetric CALL/PUT conditions, PUT setup "failed resistance
# retest"; p.6 E1: "and the reverse for PUT"; p.6 E3: "reversal from resistance after confirmation"; original p.6 E4:
# "price and flow determine direction", CALL/PUT): (name, engine, role, direction, CALL twin, mirror step). Each uses
# its twin's parameters, runs only when the twin is enabled, and only in the pipeline's mirror fallback steps (the last
# steps; step 2 only after step 1 found nothing), so it never changes a setup found before it
MIRROR_META = {
    41: ("200-day moving average breakdown", "E1", "entry", "PUT", 10, 1),
    42: ("MA20 breakdown with RSI below 50", "E1", "entry", "PUT", 39, 1),
    43: ("Failed resistance retest", "E3", "entry", "PUT", 14, 1),
    44: ("Daily trend rejection", "E3", "entry", "PUT", 19, 2),
    45: ("Red stocks with increasing volume", "E4", "entry", "PUT", 21, 2),
    46: ("Falling price with rising volume", "E4", "entry", "PUT", 22, 2),
    47: ("High red hourly volume", "E4", "entry", "PUT", 24, 2),
}


@dataclass
class Detection:
    fid: int
    engine: str
    direction: str          # CALL, PUT or NEUTRAL
    role: str               # entry, watch, bias
    tf: str
    level: float
    strength: float
    provisional: bool
    stop_ref: float = None
    note: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def name(self):
        if self.fid in FILTER_META:
            name = FILTER_META[self.fid][0]
            if self.tf in ("1h", "15m"):
                # the level fallback's intraday breaks of the daily level filters (7, 16)
                name = name.replace("Daily", "Hourly")
            return name.replace("Hourly", "15-minute") if self.tf == "15m" else name
        if self.fid in MIRROR_META:
            return MIRROR_META[self.fid][0]
        from options.flow import FLOW_META
        return FLOW_META[self.fid][0]


class FilterSet:
    def __init__(self, cfg):
        self.cfg = cfg
        self.params = {}
        self.enabled = []
        self.shadow = set()
        for fid in TECH_FILTER_IDS:
            section = "filter.%02d" % fid
            raw = cfg.section(section)
            params = {}
            for key, value in raw.items():
                # `shadow` is a routing flag, not a parameter: every other key is cast to float below, so a
                # `shadow = true` line would raise ValueError("could not convert string to float") at startup
                if key in ("enabled", "tf", "shadow"):
                    continue
                params[key] = float(value)
            params["_tf"] = raw.get("tf", "1d")
            self.params[fid] = params
            # A filter marked `shadow = true` is a strategy under forward test: its alerts go to the
            # forward-test channel instead of the subscriber channels. Absent means false.
            if str(raw.get("shadow", "false")).strip().lower() in ("1", "true", "yes", "on"):
                self.shadow.add(fid)
            if cfg.bool(section, "enabled"):
                self.enabled.append(fid)
                try:
                    FILTER_META[fid][4].format(**{k: v for k, v in params.items() if not k.startswith("_")})
                except KeyError as exc:
                    raise ValueError("[%s] is missing parameter %s" % (section, exc))
        self.levels = {k: float(v) for k, v in cfg.section("levels").items()}
        self.funcs = {fid: getattr(self, "f%02d" % fid) for fid in TECH_FILTER_IDS}
        self.m15_ids = [int(x) for x in cfg.list("engines", "setup_filters_15m")]
        wrong = [fid for fid in self.m15_ids if fid not in self.params or self.params[fid]["_tf"] != "1h"]
        if wrong:
            raise ValueError("[engines] setup_filters_15m takes hourly filters only, got %s" % wrong)
        patterns.enable_numba(cfg.bool("indicators", "use_numba"))
        self._relax = False
        logger.info("Filters enabled: %d of %d%s", len(self.enabled), len(TECH_FILTER_IDS),
                    (", shadow (forward test only): %s" % ", ".join(str(f) for f in sorted(self.shadow)))
                    if self.shadow else "")

    def run(self, ctx, market, relax_volume=False):
        """All enabled filters for one symbol. `market` gives SPY and QQQ returns for filter 1. relax_volume runs the
        E2 breakout filters without their volume floor (the volume fallback); volume still sets their strength and
        every other filter is unchanged."""
        results = []
        if not ctx.ok:
            return results
        try:
            cache = {}
            for fid in self.enabled:
                self._relax = relax_volume and fid in E2_BREAKOUTS
                try:
                    found = self.funcs[fid](ctx, self.params[fid], cache, market)
                except Exception as exc:
                    logger.exception("Filter %d failed for %s: %s", fid, ctx.symbol, exc)
                    continue
                if found:
                    results.extend(found if isinstance(found, list) else [found])
            if self.m15_ids and len(ctx.m15) and ctx.atr_15:
                # The setup layer of both files is 1H and 15m: the hourly entry filters run again on the 15-minute
                # chart, through a view of the context whose hourly bars, bundles and ATR are the 15-minute ones
                view = copy.copy(ctx)
                view.h1, view.h1i, view.vol_h1i, view.atr_h1 = ctx.m15, ctx.m15i, ctx.vol_m15i, ctx.atr_15
                cache15 = {}
                for fid in self.m15_ids:
                    if fid not in self.enabled:
                        continue
                    self._relax = relax_volume and fid in E2_BREAKOUTS
                    try:
                        found = self.funcs[fid](view, self.params[fid], cache15, market)
                    except Exception as exc:
                        logger.exception("Filter %d (15m) failed for %s: %s", fid, ctx.symbol, exc)
                        continue
                    for det in (found if isinstance(found, list) else [found]) if found else []:
                        results.append(replace(det, tf="15m", note=det.note.replace("hourly", "15m")))
        finally:
            self._relax = False
        return results

    def put_mirrors(self, ctx, step):
        """Mirror fallback: the PUT twins of one mirror step (MIRROR_META; step 1: filters 10, 39, 14; step 2: 19,
        21, 22, 24), each with its twin's parameters and only when the twin is enabled."""
        found = []
        if not ctx.ok:
            return found
        cache = {}
        for fid, meta in MIRROR_META.items():
            twin = meta[4]
            if meta[5] != step or twin not in self.enabled:
                continue
            try:
                det = getattr(self, "f%02d" % fid)(ctx, self.params[twin], cache)
            except Exception as exc:
                logger.exception("Filter %d failed for %s: %s", fid, ctx.symbol, exc)
                continue
            if det:
                found.append(det)
        return found

    def f41(self, ctx, p, cache):
        sma200 = ctx.d.sma200
        if last(sma200) is None:
            return None
        values = sma200.values
        hit = self._cross_daily(ctx, lambda i: values[min(i, len(values) - 1)], False, p["max_bars_since"], 0.0)
        if hit:
            return self._det(41, "PUT", "1d", values[-1], 0.75, hit[0], stop_ref=values[-1] + (ctx.atr_d or 0),
                             note="close below SMA200 %.2f" % values[-1])
        return None

    def f42(self, ctx, p, cache):
        sma20 = ctx.d.sma20.values
        rsi_now = last(ctx.d.rsi)
        if np.isnan(sma20[-1]) or rsi_now is None:
            return None
        hit = self._cross_daily(ctx, lambda i: sma20[min(i, len(sma20) - 1)], False, p["max_bars_since"], 0.0)
        if hit and rsi_now < 100.0 - p["rsi_min"]:
            return self._det(42, "PUT", "1d", sma20[-1], 0.6, hit[0], stop_ref=sma20[-1] + 0.5 * (ctx.atr_d or 0),
                             note="below SMA20, RSI %.0f" % rsi_now)
        return None

    def f43(self, ctx, p, cache):
        n = int(p["recent_breakout_bars"])
        levels = self._levels(ctx, cache, "support")
        frame = ctx.daily
        if len(frame) < n + 2 or not ctx.atr_d:
            return None
        closes, highs = frame["close"].values, frame["high"].values
        for level, touches in levels:
            broke = [i for i in range(len(closes) - n, len(closes)) if closes[i] < level <= closes[i - 1]]
            if not broke:
                continue
            after = broke[-1] + 1
            candidates = [(highs[i], closes[i], False) for i in range(after, len(closes))]
            if ctx.forming_daily is not None and ctx.price:
                candidates.append((ctx.forming_daily["high"], ctx.price, True))
            for high, close, provisional in candidates[-2:]:
                if abs(high - level) <= p["retest_atr"] * ctx.atr_d and close < level:
                    return self._det(43, "PUT", "1d", level, 0.85, provisional, stop_ref=max(high, level),
                                     note="retest of %.2f failed" % level)
        return None

    def _falling_resistance(self, ctx, cache, p_sma):
        line = self._lines(ctx, ctx.daily, cache, "d", "resistance", "down")
        values = []
        if line is not None:
            values.append(("trendline", lambda i, ln=line: ln.at(i)))
        sma = ctx.d.sma50 if int(p_sma) == 50 else ctx.d.sma20
        if last(sma) is not None and len(sma) > 5 and sma.iloc[-1] < sma.iloc[-5]:
            arr = sma.values
            values.append(("SMA%d" % int(p_sma), lambda i, a=arr: a[min(i, len(a) - 1)]))
        return values

    def f44(self, ctx, p, cache):
        frame = ctx.daily
        if len(frame) < 10 or not ctx.atr_d:
            return None
        lows, highs = frame["low"].values, frame["high"].values
        k = int(p["touch_bars"])
        for name, value_at in self._falling_resistance(ctx, cache, p["sma"]):
            n = len(frame)
            touched = any(abs(highs[i] - value_at(i)) <= p["proximity_atr"] * ctx.atr_d for i in range(n - k, n))
            if not touched:
                continue
            row = frame.iloc[-1]
            if row["close"] < row["open"] and row["close"] < lows[-2]:
                return self._det(44, "PUT", "1d", lows[-1], 0.75, False, stop_ref=highs[-k:].max(),
                                 note="rejection from %s" % name)
            if ctx.forming_daily is not None and ctx.price and ctx.price < ctx.forming_daily["open"] and \
                    ctx.price < lows[-1]:
                return self._det(44, "PUT", "1d", lows[-1], 0.7, True, stop_ref=highs[-k:].max(),
                                 note="rejection from %s (live)" % name)
        return None

    def f45(self, ctx, p, cache):
        frame = ctx.daily
        vols = ctx.last_volumes(ctx.d, 2)
        if vols is None:
            return None
        row = frame.iloc[-1]
        ok, ratio = self._vol_ok_daily(ctx, len(frame) - 1, p["volume_mult"])
        if row["close"] < row["open"] and vols[-1] > vols[-2] and ok:
            return self._det(45, "PUT", "1d", row["low"], self._strength(ratio, p["volume_mult"]), False,
                             stop_ref=row["high"], note="red with rising volume")
        if ctx.forming_daily is not None and ctx.price:
            f = ctx.forming_daily
            ok, ratio = self._vol_ok_daily(ctx, None, p["volume_mult"])
            expected_prev = vols[-1] * ctx.day_fraction if ctx.day_fraction else None
            if ctx.price < f["open"] and ok and expected_prev and ctx.forming_volume is not None and \
                    ctx.forming_volume > expected_prev:
                # level = the last completed day's low (twin of filter 21's live branch)
                return self._det(45, "PUT", "1d", row["low"], self._strength(ratio, p["volume_mult"]), True,
                                 stop_ref=f["high"], note="red with rising volume (live)")
        return None

    def f46(self, ctx, p, cache):
        k = int(p["bars"])
        frame = ctx.daily
        if len(frame) < k + 1:
            return None
        vols = ctx.last_volumes(ctx.d, k + 1)
        if vols is None:
            return None
        closes = frame["close"].values
        if all(closes[-i] < closes[-i - 1] and vols[-i] > vols[-i - 1] for i in range(1, k + 1)):
            return self._det(46, "PUT", "1d", frame["low"].iloc[-1], 0.65, False, stop_ref=frame["high"].iloc[-k],
                             note="%d days of falling price and rising volume" % k)
        return None

    def f47(self, ctx, p, cache):
        if len(ctx.h1) < 55:
            return None
        row = ctx.h1.iloc[-1]
        ratio = ctx.completed_volume_ratio(ctx.h1i)
        if row["close"] < row["open"] and ratio is not None and ratio >= p["volume_mult"]:
            return self._det(47, "PUT", "1h", row["low"], self._strength(ratio, p["volume_mult"]), False,
                             stop_ref=row["high"], note="hourly volume %.1fx" % ratio)
        return None

    def intraday_level_breaks(self, ctx):
        """Level fallback: the horizontal resistance and support breaks of filters 7 and 16 on completed 1H and 15m
        bars (both files: the setup layer is 1H and 15m, and E2 includes horizontal resistance). A level is a cluster
        of at least level_min_touches intraday swing highs or lows within level_tolerance_atr; the break is a close
        through it within the filter's max_bars_since bars. No volume floor: the volume ratio only sets the strength."""
        found = []
        lv = self.levels
        frames = [("1h", ctx.h1, ctx.h1i, ctx.atr_h1)]
        if len(ctx.m15) and ctx.atr_15:
            frames.append(("15m", ctx.m15, ctx.m15i, ctx.atr_15))
        for tf, frame, bundle, atr_value in frames:
            if not atr_value or len(frame) < 20:
                continue
            closes = frame["close"].values
            n = len(closes)
            for fid, kind, above in ((7, "resistance", True), (16, "support", False)):
                if fid not in self.enabled:
                    continue
                p = self.params[fid]
                try:
                    levels = patterns.horizontal_levels(frame, kind, int(lv["pivot_left_intraday"]),
                                                        int(lv["pivot_right_intraday"]),
                                                        int(lv["level_lookback_intraday"]),
                                                        lv["level_tolerance_atr"] * atr_value,
                                                        int(lv["level_min_touches"]))
                    best = None
                    for level, touches in levels:
                        for ago in range(int(p["max_bars_since"])):
                            i = n - 1 - ago
                            if i < 1:
                                break
                            crossed = (closes[i] > level >= closes[i - 1]) if above else \
                                (closes[i] < level <= closes[i - 1])
                            if crossed:
                                if best is None or ago < best[1]:
                                    best = (level, ago, touches, ctx.completed_volume_ratio(bundle, i) or 0.0)
                                break
                except Exception as exc:
                    logger.exception("Level fallback %d (%s) failed for %s: %s", fid, tf, ctx.symbol, exc)
                    continue
                if best:
                    level, _ago, touches, ratio = best
                    found.append(self._det(fid, "CALL" if above else "PUT", tf, level,
                                           self._strength(ratio, p["volume_mult"]) + 0.05 * (touches - 2), False,
                                           stop_ref=level, note="%s horizontal %s %.2f (%d touches)" % (
                                               tf, kind, level, touches)))
        return found

    # ------------------------------------------------------------------------------------------------ helpers
    def _det(self, fid, direction, tf, level, strength, provisional, stop_ref=None, note="", role=None):
        meta = FILTER_META[fid] if fid in FILTER_META else MIRROR_META[fid]
        return Detection(fid=fid, engine=meta[1], direction=direction, role=role or meta[2], tf=tf,
                         level=float(level) if level is not None else None, strength=float(max(0.0, min(1.0, strength))),
                         provisional=provisional, stop_ref=stop_ref, note=note)

    def _lines(self, ctx, frame, cache, key, kind, slope_rule, daily=True):
        name = (key, kind, slope_rule)
        if name in cache:
            return cache[name]
        lv = self.levels
        left = int(lv["pivot_left_daily" if daily else "pivot_left_intraday"])
        right = int(lv["pivot_right_daily" if daily else "pivot_right_intraday"])
        lookback = int(lv["trendline_lookback_daily" if daily else "trendline_lookback_intraday"])
        atr_value = ctx.atr_d if daily else (ctx.atr_h1 or ctx.atr_d)
        tolerance = lv["trendline_tolerance_atr"] * (atr_value or 0.0)
        line = patterns.trendline(frame, kind, left, right, lookback, tolerance, slope_rule)
        cache[name] = line
        return line

    def _levels(self, ctx, cache, kind):
        name = ("hlevels", kind)
        if name in cache:
            return cache[name]
        lv = self.levels
        found = patterns.horizontal_levels(ctx.daily, kind, int(lv["pivot_left_daily"]), int(lv["pivot_right_daily"]),
                                           int(lv["level_lookback_daily"]),
                                           lv["level_tolerance_atr"] * (ctx.atr_d or 0.0),
                                           int(lv["level_min_touches"]))
        cache[name] = found
        return found

    def _vol_ok_daily(self, ctx, index, mult):
        """Volume test for a completed daily bar (against the 50-day average) or today's forming bar (time-of-day
        relative volume). index None means the forming bar. A symbol without traded volume (SPX) is tested on the
        volume of its proxy (SPY). In the volume fallback the test always passes and the ratio only sets strength."""
        if self._relax:
            ratio = ctx.forming_volume_ratio() if index is None else ctx.completed_volume_ratio(ctx.d, index)
            return True, ratio or 0.0
        if not mult:
            return True, 1.0
        if index is None:
            ratio = ctx.forming_volume_ratio()
        else:
            ratio = ctx.completed_volume_ratio(ctx.d, index)
        if ratio is None:
            return False, 0.0
        return ratio >= mult, ratio

    def _cross_daily(self, ctx, level_at, above, max_bars, vol_mult):
        """Close crossing a level (value function of bar index) on a completed bar within max_bars, or on today's
        forming bar (provisional). Returns (provisional, bars_ago, vol_ratio) or None."""
        closes = ctx.daily["close"].values
        n = len(closes)
        for ago in range(0, int(max_bars)):
            i = n - 1 - ago
            if i < 1:
                break
            now_lv, prev_lv = level_at(i), level_at(i - 1)
            if above and closes[i] > now_lv and closes[i - 1] <= prev_lv:
                ok, ratio = self._vol_ok_daily(ctx, i, vol_mult)
                if ok:
                    return False, ago, ratio
            if not above and closes[i] < now_lv and closes[i - 1] >= prev_lv:
                ok, ratio = self._vol_ok_daily(ctx, i, vol_mult)
                if ok:
                    return False, ago, ratio
        if ctx.forming_daily is not None:
            price = ctx.price
            lv_today = level_at(n)
            lv_last = level_at(n - 1)
            if above and price > lv_today and closes[-1] <= lv_last:
                ok, ratio = self._vol_ok_daily(ctx, None, vol_mult)
                if ok:
                    return True, -1, ratio
            if not above and price < lv_today and closes[-1] >= lv_last:
                ok, ratio = self._vol_ok_daily(ctx, None, vol_mult)
                if ok:
                    return True, -1, ratio
        return None

    @staticmethod
    def _strength(ratio, mult, base=0.65):
        if not ratio or not mult:
            return base
        return base + 0.35 * min(1.0, max(0.0, (ratio / mult) - 1.0))

    def _cross_hourly(self, ctx, level_at, above, max_bars, vol_mult):
        frame = ctx.h1
        closes = frame["close"].values
        n = len(closes)
        for ago in range(0, int(max_bars)):
            i = n - 1 - ago
            if i < 1:
                break
            now_lv, prev_lv = level_at(i), level_at(i - 1)
            crossed = (closes[i] > now_lv and closes[i - 1] <= prev_lv) if above else \
                (closes[i] < now_lv and closes[i - 1] >= prev_lv)
            if crossed:
                ratio = ctx.completed_volume_ratio(ctx.h1i, i)
                if self._relax:
                    return ago, ratio or 0.0
                if ratio is not None and ratio >= vol_mult:
                    return ago, ratio
        return None

    # ------------------------------------------------------------------------------------------------ E1
    def f01(self, ctx, p, cache, market):
        closes = ctx.daily_f["close"] if ctx.forming_daily else ctx.daily["close"]
        n = int(p["lookback"])
        if len(closes) <= n or not market or ctx.info.kind != "STK":
            return None
        mine = (float(ctx.price) / float(closes.iloc[-n - 1]) - 1.0) * 100.0
        bench = max(market.get("SPY", 0.0), market.get("QQQ", 0.0))
        weak_bench = min(market.get("SPY", 0.0), market.get("QQQ", 0.0))
        if mine - bench >= p["min_excess_pct"]:
            return self._det(1, "CALL", "1d", ctx.price, 0.6 + min(0.4, (mine - bench) / 20.0), False,
                             note="RS +%.1f%% vs index" % (mine - bench))
        if mine - weak_bench <= -p["min_excess_pct"]:
            return self._det(1, "PUT", "1d", ctx.price, 0.6 + min(0.4, (weak_bench - mine) / 20.0), False,
                             note="RS %.1f%% vs index" % (mine - weak_bench))
        return None

    def f10(self, ctx, p, cache, market):
        sma200 = ctx.d.sma200
        if last(sma200) is None:
            return None
        values = sma200.values
        hit = self._cross_daily(ctx, lambda i: values[min(i, len(values) - 1)], True, p["max_bars_since"], 0.0)
        if hit:
            return self._det(10, "CALL", "1d", values[-1], 0.75, hit[0], stop_ref=values[-1] - (ctx.atr_d or 0),
                             note="close above SMA200 %.2f" % values[-1])
        return None

    def f35(self, ctx, p, cache, market):
        if crossed_above(ctx.d.sma50, ctx.d.sma200, int(p["max_bars_since"])):
            return self._det(35, "CALL", "1d", last(ctx.d.sma50), 0.7, False, note="golden cross")
        return None

    def f36(self, ctx, p, cache, market):
        if crossed_below(ctx.d.sma50, ctx.d.sma200, int(p["max_bars_since"])):
            return self._det(36, "PUT", "1d", last(ctx.d.sma50), 0.7, False, note="death cross")
        return None

    def _ema_alignment(self, ctx, bull, max_bars):
        e10, e25, e50 = ctx.h1i.ema10.values, ctx.h1i.ema25.values, ctx.h1i.ema50.values
        n = len(e10)
        if n < 60 or np.isnan(e50[-1]):
            return False
        def aligned(i):
            return (e10[i] > e25[i] > e50[i]) if bull else (e10[i] < e25[i] < e50[i])
        if not aligned(n - 1):
            return False
        return any(not aligned(n - 1 - k) for k in range(1, int(max_bars) + 1))

    def f37(self, ctx, p, cache, market):
        if self._ema_alignment(ctx, True, p["max_bars_since"]):
            return self._det(37, "CALL", "1h", last(ctx.h1i.ema10), 0.65, False,
                             stop_ref=last(ctx.h1i.ema50), note="EMA10>25>50 hourly")
        return None

    def f38(self, ctx, p, cache, market):
        if self._ema_alignment(ctx, False, p["max_bars_since"]):
            return self._det(38, "PUT", "1h", last(ctx.h1i.ema10), 0.65, False,
                             stop_ref=last(ctx.h1i.ema50), note="EMA10<25<50 hourly")
        return None

    def f39(self, ctx, p, cache, market):
        sma20 = ctx.d.sma20.values
        rsi_now = last(ctx.d.rsi)
        if np.isnan(sma20[-1]) or rsi_now is None:
            return None
        hit = self._cross_daily(ctx, lambda i: sma20[min(i, len(sma20) - 1)], True, p["max_bars_since"], 0.0)
        if hit and rsi_now > p["rsi_min"]:
            return self._det(39, "CALL", "1d", sma20[-1], 0.6, hit[0], stop_ref=sma20[-1] - 0.5 * ctx.atr_d,
                             note="above SMA20, RSI %.0f" % rsi_now)
        return None

    # ------------------------------------------------------------------------------------------------ E2
    def f02(self, ctx, p, cache, market):
        line = self._lines(ctx, ctx.daily, cache, "d", "resistance", "down")
        if line is None:
            return None
        hit = self._cross_daily(ctx, line.at, True, p["max_bars_since"], p["volume_mult"])
        if hit:
            level = line.at(len(ctx.daily))
            return self._det(2, "CALL", "1d", level, self._strength(hit[2], p["volume_mult"]), hit[0],
                             stop_ref=level, note="trendline %.2f" % level)
        return None

    def f15(self, ctx, p, cache, market):
        line = self._lines(ctx, ctx.daily, cache, "d", "support", "up")
        if line is None:
            return None
        hit = self._cross_daily(ctx, line.at, False, p["max_bars_since"], p["volume_mult"])
        if hit:
            level = line.at(len(ctx.daily))
            return self._det(15, "PUT", "1d", level, self._strength(hit[2], p["volume_mult"]), hit[0],
                             stop_ref=level, note="trendline %.2f" % level)
        return None

    def f03(self, ctx, p, cache, market):
        line = self._lines(ctx, ctx.h1, cache, "h", "resistance", "any", daily=False)
        if line is None:
            return None
        hit = self._cross_hourly(ctx, line.at, True, p["max_bars_since"], p["volume_mult"])
        if hit:
            level = line.at(len(ctx.h1))
            return self._det(3, "CALL", "1h", level, self._strength(hit[1], p["volume_mult"]), False,
                             stop_ref=level, note="hourly resistance line %.2f" % level)
        return None

    def f17(self, ctx, p, cache, market):
        line = self._lines(ctx, ctx.h1, cache, "h", "support", "any", daily=False)
        if line is None:
            return None
        hit = self._cross_hourly(ctx, line.at, False, p["max_bars_since"], p["volume_mult"])
        if hit:
            level = line.at(len(ctx.h1))
            return self._det(17, "PUT", "1h", level, self._strength(hit[1], p["volume_mult"]), False,
                             stop_ref=level, note="hourly support line %.2f" % level)
        return None

    def _triangle(self, ctx, p, cache):
        name = ("triangle", int(p["lookback"]))
        if name in cache:
            return cache[name]
        lv = self.levels
        result = patterns.triangle(ctx.daily, int(p["lookback"]), 3, 3,
                                   lv["trendline_tolerance_atr"] * (ctx.atr_d or 0.0),
                                   p["flat_slope_atr"] * (ctx.atr_d or 0.0))
        cache[name] = result
        return result

    def f04(self, ctx, p, cache, market):
        tri = self._triangle(ctx, p, cache)
        if not tri:
            return None
        top, bottom = tri
        hit = self._cross_daily(ctx, top.at, True, 2, p["volume_mult"])
        if hit:
            level = top.at(len(ctx.daily))
            return self._det(4, "CALL", "1d", level, self._strength(hit[2], p["volume_mult"]), hit[0],
                             stop_ref=level, note="triangle top %.2f" % level)
        return None

    def f18(self, ctx, p, cache, market):
        tri = self._triangle(ctx, p, cache)
        if not tri:
            return None
        top, bottom = tri
        hit = self._cross_daily(ctx, bottom.at, False, 2, p["volume_mult"])
        if hit:
            level = bottom.at(len(ctx.daily))
            return self._det(18, "PUT", "1d", level, self._strength(hit[2], p["volume_mult"]), hit[0],
                             stop_ref=level, note="triangle bottom %.2f" % level)
        return None

    def f05(self, ctx, p, cache, market):
        n = int(p["lookback"])
        highs = ctx.daily["high"].values
        closes = ctx.daily["close"].values
        if len(highs) < n + 2:
            return None
        prior_high = highs[-n - 1:-1].max()
        if closes[-1] > prior_high and closes[-2] <= highs[-n - 2:-2].max():
            return self._det(5, "CALL", "1d", prior_high, 0.75, False, stop_ref=prior_high,
                             note="new %d-bar high" % n)
        top = highs[-n:].max()
        if ctx.forming_daily is not None and ctx.price > top:
            return self._det(5, "CALL", "1d", top, 0.7, True, stop_ref=top, note="new %d-bar high (live)" % n)
        return None

    def f06(self, ctx, p, cache, market):
        atr_value = ctx.atr_d
        bars = []
        frame = ctx.daily
        if len(frame) >= 2:
            row, prev = frame.iloc[-1], frame.iloc[-2]
            bars.append((row["open"], row["high"], row["low"], row["close"], prev["high"], len(frame) - 1, False))
        if ctx.forming_daily is not None and len(frame) >= 1:
            f = ctx.forming_daily
            bars.append((f["open"], f["high"], f["low"], ctx.price, frame["high"].iloc[-1], None, True))
        for o, h, l, c, prev_high, index, provisional in bars:
            rng = h - l
            if rng <= 0 or not atr_value:
                continue
            pos = (c - l) / rng
            ok, ratio = self._vol_ok_daily(ctx, index, p["volume_mult"])
            if rng >= p["range_atr_mult"] * atr_value and pos >= p["close_pos_min"] and c > prev_high and c > o and ok:
                return self._det(6, "CALL", "1d", prev_high, self._strength(ratio, p["volume_mult"]), provisional,
                                 stop_ref=l + 0.5 * rng, note="launch bar %.1f ATR" % (rng / atr_value))
        return None

    def _resistance_break(self, ctx, cache, kind, max_bars, vol_mult):
        levels = self._levels(ctx, cache, "resistance" if kind == "up" else "support")
        closes = ctx.daily["close"].values
        best = None
        for level, touches in levels:
            hit = self._cross_daily(ctx, lambda i, lv=level: lv, kind == "up", max_bars, vol_mult)
            if hit and (best is None or hit[1] < best[1][1]):
                best = (level, hit, touches)
        return best

    def f07(self, ctx, p, cache, market):
        found = self._resistance_break(ctx, cache, "up", p["max_bars_since"], p["volume_mult"])
        if found:
            level, hit, touches = found
            return self._det(7, "CALL", "1d", level, self._strength(hit[2], p["volume_mult"]) + 0.05 * (touches - 2),
                             hit[0], stop_ref=level, note="resistance %.2f (%d touches)" % (level, touches))
        return None

    def f16(self, ctx, p, cache, market):
        found = self._resistance_break(ctx, cache, "down", p["max_bars_since"], p["volume_mult"])
        if found:
            level, hit, touches = found
            return self._det(16, "PUT", "1d", level, self._strength(hit[2], p["volume_mult"]) + 0.05 * (touches - 2),
                             hit[0], stop_ref=level, note="support %.2f (%d touches)" % (level, touches))
        return None

    def f08(self, ctx, p, cache, market):
        levels = sorted(level for level, _t in self._levels(ctx, cache, "resistance"))
        closes = ctx.daily["close"].values
        n = int(p["recent_breakout_bars"])
        if len(levels) < 2 or len(closes) < n + 2:
            return None
        price = ctx.price
        broken = [lv for lv in levels if lv < price]
        if len(broken) < 2:
            return None
        second, first = broken[-1], broken[-2]
        window = closes[-n - 1:]
        crossed_first = any(window[i] > first >= window[i - 1] for i in range(1, len(window)))
        was_below_second = window.min() <= second
        if crossed_first and was_below_second:
            provisional = closes[-1] <= second
            return self._det(8, "CALL", "1d", second, 0.8, provisional, stop_ref=second,
                             note="second resistance %.2f after %.2f" % (second, first))
        return None

    def f09(self, ctx, p, cache, market):
        hits = []
        for fid in (2, 4, 5, 7):
            if fid in self.enabled:
                d = self.funcs[fid](ctx, self.params[fid], cache, market)
                if d and d.direction == "CALL":
                    hits.append(d)
        signals = len(hits)
        if signals < p["min_signals"]:
            return None
        if ctx.forming_daily is not None and any(d.provisional for d in hits):
            f = ctx.forming_daily
            rng = f["high"] - f["low"]
            pos = (ctx.price - f["low"]) / rng if rng > 0 else 0
            ok, ratio = self._vol_ok_daily(ctx, None, p["volume_mult"])
            provisional = True
        else:
            row = ctx.daily.iloc[-1]
            rng = row["high"] - row["low"]
            pos = (row["close"] - row["low"]) / rng if rng > 0 else 0
            ok, ratio = self._vol_ok_daily(ctx, len(ctx.daily) - 1, p["volume_mult"])
            provisional = False
        if ok and pos >= p["close_pos_min"]:
            return self._det(9, "CALL", "1d", ctx.daily["high"].iloc[-1], 0.9, provisional,
                             note="%d breakout filters agree" % signals)
        return None

    def f20(self, ctx, p, cache, market):
        args = (int(p["cup_bars"]), int(p["handle_bars"]), p["min_depth"], p["max_depth"], p["rim_tolerance"],
                p["handle_max_retrace"])
        closes = ctx.daily["close"].values
        prior = patterns.cup_and_handle(ctx.daily.iloc[:-1], *args) if len(closes) >= 2 else None
        if prior and closes[-1] > prior["level"] >= closes[-2]:
            return self._det(20, "CALL", "1d", prior["level"], 0.8, False, stop_ref=prior["level"],
                             note="cup depth %.0f%%, closed above handle high %.2f" % (prior["depth"] * 100,
                                                                                      prior["level"]))
        cup = patterns.cup_and_handle(ctx.daily, *args)
        if not cup:
            return None
        level = cup["level"]
        if ctx.forming_daily is not None and ctx.price > level:
            return self._det(20, "CALL", "1d", level, 0.8, True, stop_ref=level,
                             note="cup depth %.0f%%, handle high %.2f" % (cup["depth"] * 100, level))
        return None

    # ------------------------------------------------------------------------------------------------ E3
    def f11(self, ctx, p, cache, market):
        line = self._lines(ctx, ctx.daily, cache, "d", "support", "up")
        if line is None or not ctx.atr_d:
            return None
        value = line.at(len(ctx.daily))
        if 0 <= ctx.price - value <= p["proximity_atr"] * ctx.atr_d:
            return self._det(11, "CALL", "1d", value, 0.5, False, stop_ref=value - 0.5 * ctx.atr_d,
                             note="near rising support %.2f" % value)
        return None

    def f12(self, ctx, p, cache, market):
        line = self._lines(ctx, ctx.daily, cache, "d", "resistance", "all")
        if line is None or not ctx.atr_d:
            return None
        value = line.at(len(ctx.daily))
        if 0 <= value - ctx.price <= p["proximity_atr"] * ctx.atr_d:
            return self._det(12, "NEUTRAL", "1d", value, 0.5, False, note="near resistance line %.2f" % value)
        return None

    def f13(self, ctx, p, cache, market):
        for level, touches in self._levels(ctx, cache, "resistance"):
            if ctx.atr_d and 0 <= level - ctx.price <= p["proximity_atr"] * ctx.atr_d:
                return self._det(13, "NEUTRAL", "1d", level, 0.5, False,
                                 note="near resistance %.2f (%d touches)" % (level, touches))
        return None

    def f14(self, ctx, p, cache, market):
        n = int(p["recent_breakout_bars"])
        levels = self._levels(ctx, cache, "resistance")
        frame = ctx.daily
        if len(frame) < n + 2 or not ctx.atr_d:
            return None
        closes, lows = frame["close"].values, frame["low"].values
        for level, touches in levels:
            broke = [i for i in range(len(closes) - n, len(closes)) if closes[i] > level >= closes[i - 1]]
            if not broke:
                continue
            after = broke[-1] + 1
            candidates = [(lows[i], closes[i], False) for i in range(after, len(closes))]
            if ctx.forming_daily is not None:
                candidates.append((ctx.forming_daily["low"], ctx.price, True))
            for low, close, provisional in candidates[-2:]:
                if abs(low - level) <= p["retest_atr"] * ctx.atr_d and close > level:
                    return self._det(14, "CALL", "1d", level, 0.85, provisional, stop_ref=min(low, level),
                                     note="retest of %.2f held" % level)
        return None

    def _rising_support(self, ctx, cache, p_sma):
        line = self._lines(ctx, ctx.daily, cache, "d", "support", "up")
        values = []
        n = len(ctx.daily)
        if line is not None:
            values.append(("trendline", lambda i, ln=line: ln.at(i)))
        sma = ctx.d.sma50 if int(p_sma) == 50 else ctx.d.sma20
        if last(sma) is not None and len(sma) > 5 and sma.iloc[-1] > sma.iloc[-5]:
            arr = sma.values
            values.append(("SMA%d" % int(p_sma), lambda i, a=arr: a[min(i, len(a) - 1)]))
        return values

    def f19(self, ctx, p, cache, market):
        frame = ctx.daily
        if len(frame) < 10 or not ctx.atr_d:
            return None
        lows, highs = frame["low"].values, frame["high"].values
        for name, value_at in self._rising_support(ctx, cache, p["sma"]):
            n = len(frame)
            touched = any(abs(lows[i] - value_at(i)) <= p["proximity_atr"] * ctx.atr_d
                          for i in range(n - int(p["touch_bars"]), n))
            if not touched:
                continue
            row = frame.iloc[-1]
            if row["close"] > row["open"] and row["close"] > highs[-2]:
                return self._det(19, "CALL", "1d", highs[-1], 0.75, False, stop_ref=lows[-int(p["touch_bars"]):].min(),
                                 note="rebound from %s" % name)
            if ctx.forming_daily is not None and ctx.price > ctx.forming_daily["open"] and ctx.price > highs[-1]:
                return self._det(19, "CALL", "1d", highs[-1], 0.7, True, stop_ref=lows[-int(p["touch_bars"]):].min(),
                                 note="rebound from %s (live)" % name)
        return None

    def _groups(self, ctx, bull):
        h = ctx.h1i
        if len(h.close) < 30:
            return 0
        close = h.close.values
        groups = 0
        if bull:
            groups += int(close[-1] > h.ema10.values[-1])
            groups += int(h.rsi.values[-1] > h.rsi.values[-2] and h.macd_hist.values[-1] > h.macd_hist.values[-2])
            vol_ratio = ctx.completed_volume_ratio(h)
            groups += int(vol_ratio is not None and vol_ratio >= 1.0)
            groups += int(close[-1] > h.bb_lower.values[-1] and close[-2] <= h.bb_lower.values[-2] * 1.005)
        else:
            groups += int(close[-1] < h.ema10.values[-1])
            groups += int(h.rsi.values[-1] < h.rsi.values[-2] and h.macd_hist.values[-1] < h.macd_hist.values[-2])
            vol_ratio = ctx.completed_volume_ratio(h)
            groups += int(vol_ratio is not None and vol_ratio >= 1.0)
            groups += int(close[-1] < h.bb_upper.values[-1] and close[-2] >= h.bb_upper.values[-2] * 0.995)
        return groups

    def f28(self, ctx, p, cache, market):
        h = ctx.h1i
        frame = ctx.h1
        k = int(p["oversold_lookback"])
        g = int(p["green_bars"])
        if len(frame) < k + 30:
            return None
        rsi_vals = h.rsi.values
        if not (np.nanmin(rsi_vals[-k:]) < p["rsi_oversold"]):
            return None
        green = all(frame["close"].values[-i] > frame["open"].values[-i] for i in range(1, g + 1))
        if not green:
            return None
        groups = self._groups(ctx, True)
        if groups >= p["min_groups"]:
            det = self._det(28, "CALL", "1h", frame["high"].values[-1], 0.6 + 0.1 * groups, False,
                            stop_ref=frame["low"].values[-k:].min(), note="hourly rebound, %d groups" % groups)
            cache["f28"] = det
            return det
        return None

    def f29(self, ctx, p, cache, market):
        h = ctx.h1i
        frame = ctx.h1
        k = int(p["overbought_lookback"])
        g = int(p["red_bars"])
        if len(frame) < k + 30:
            return None
        if not (np.nanmax(h.rsi.values[-k:]) > p["rsi_overbought"]):
            return None
        red = all(frame["close"].values[-i] < frame["open"].values[-i] for i in range(1, g + 1))
        if not red:
            return None
        groups = self._groups(ctx, False)
        if groups >= p["min_groups"]:
            return self._det(29, "PUT", "1h", frame["low"].values[-1], 0.6 + 0.1 * groups, False,
                             stop_ref=frame["high"].values[-k:].max(), note="hourly bearish reversal, %d groups" % groups)
        return None

    def f30(self, ctx, p, cache, market):
        rebound = cache.get("f28")
        if rebound is None and 28 in self.enabled:
            rebound = self.f28(ctx, self.params[28], cache, market)
        if rebound is None or not ctx.atr_d:
            return None
        low_today = ctx.forming_daily["low"] if ctx.forming_daily else ctx.daily["low"].iloc[-1]
        near = False
        for level, _t in self._levels(ctx, cache, "support"):
            near = near or abs(low_today - level) <= p["daily_proximity_atr"] * ctx.atr_d
        for _name, value_at in self._rising_support(ctx, cache, 50):
            near = near or abs(low_today - value_at(len(ctx.daily))) <= p["daily_proximity_atr"] * ctx.atr_d
        if near:
            return self._det(30, "CALL", "1h", rebound.level, 0.9, False, stop_ref=rebound.stop_ref,
                             note="hourly rebound at daily support")
        return None

    def f31(self, ctx, p, cache, market):
        d = ctx.d
        frame = ctx.daily
        if last(d.sma200) is None or not ctx.atr_d:
            return None
        if not (frame["close"].iloc[-1] > d.sma200.iloc[-1] and d.sma50.iloc[-1] > d.sma200.iloc[-1]):
            return None
        k = int(p["drop_bars"])
        highs = frame["high"].values[-k - 1:]
        lows = frame["low"].values[-k - 1:]
        hi_pos, lo_pos = int(np.argmax(highs)), int(np.argmin(lows))
        if hi_pos >= lo_pos:
            return None
        drop_low = float(lows[lo_pos])
        drop = float(highs[hi_pos]) - drop_low
        if drop < p["drop_atr_mult"] * ctx.atr_d:
            return None
        row = frame.iloc[-1]
        near_low = drop_low + 0.5 * ctx.atr_d
        if row["close"] > row["open"] and row["low"] <= near_low:
            return self._det(31, "CALL", "1d", row["high"], 0.7, False, stop_ref=drop_low,
                             note="green bar after %.1f ATR drop in uptrend" % (drop / ctx.atr_d))
        if ctx.forming_daily is not None and ctx.price > ctx.forming_daily["open"] and ctx.price > row["high"] and \
                min(row["low"], ctx.forming_daily["low"]) <= near_low:
            return self._det(31, "CALL", "1d", row["high"], 0.65, True, stop_ref=drop_low,
                             note="bounce after %.1f ATR drop in uptrend (live)" % (drop / ctx.atr_d))
        return None

    # ------------------------------------------------------------------------------------------------ E4
    def f21(self, ctx, p, cache, market):
        frame = ctx.daily
        vols = ctx.last_volumes(ctx.d, 2)
        if vols is None:
            return None
        row = frame.iloc[-1]
        ok, ratio = self._vol_ok_daily(ctx, len(frame) - 1, p["volume_mult"])
        if row["close"] > row["open"] and vols[-1] > vols[-2] and ok:
            return self._det(21, "CALL", "1d", row["high"], self._strength(ratio, p["volume_mult"]), False,
                             stop_ref=row["low"], note="green with rising volume")
        if ctx.forming_daily is not None:
            f = ctx.forming_daily
            ok, ratio = self._vol_ok_daily(ctx, None, p["volume_mult"])
            expected_prev = vols[-1] * ctx.day_fraction if ctx.day_fraction else None
            if ctx.price > f["open"] and ok and expected_prev and ctx.forming_volume is not None and \
                    ctx.forming_volume > expected_prev:
                # level = the last completed day's high (as f06, f19, f31): the forming high moves with every bar, so
                # no 5m close could ever confirm it
                return self._det(21, "CALL", "1d", row["high"], self._strength(ratio, p["volume_mult"]), True,
                                 stop_ref=f["low"], note="green with rising volume (live)")
        return None

    def f22(self, ctx, p, cache, market):
        k = int(p["bars"])
        frame = ctx.daily
        if len(frame) < k + 1:
            return None
        vols = ctx.last_volumes(ctx.d, k + 1)
        if vols is None:
            return None
        closes = frame["close"].values
        if all(closes[-i] > closes[-i - 1] and vols[-i] > vols[-i - 1] for i in range(1, k + 1)):
            return self._det(22, "CALL", "1d", frame["high"].iloc[-1], 0.65, False, stop_ref=frame["low"].iloc[-k],
                             note="%d days of rising price and volume" % k)
        return None

    def f23(self, ctx, p, cache, market):
        if ctx.rvol is None:
            return None
        if ctx.rvol >= p["rvol_min"]:
            prev_close = ctx.daily["close"].iloc[-1]
            direction = "CALL" if ctx.price > prev_close else "PUT"
            return self._det(23, direction, "1d", ctx.price, min(1.0, 0.5 + 0.1 * ctx.rvol), True,
                             note="relative volume %.1fx" % ctx.rvol, role="watch")
        return None

    def f24(self, ctx, p, cache, market):
        if len(ctx.h1) < 55:
            return None
        row = ctx.h1.iloc[-1]
        ratio = ctx.completed_volume_ratio(ctx.h1i)
        if row["close"] > row["open"] and ratio is not None and ratio >= p["volume_mult"]:
            return self._det(24, "CALL", "1h", row["high"], self._strength(ratio, p["volume_mult"]), False,
                             stop_ref=row["low"], note="hourly volume %.1fx" % ratio)
        return None

    def f25(self, ctx, p, cache, market):
        pct = last(ctx.d.bb_width_pct)
        if pct is not None and pct <= p["width_pct_max"]:
            return self._det(25, "NEUTRAL", "1d", ctx.price, 0.5, False, note="Bollinger width pct %.0f" % pct)
        return None

    def _explosion(self, ctx, p, up):
        h = ctx.h1i
        frame = ctx.h1
        k = int(p["squeeze_bars"])
        if len(frame) < k + 40:
            return None
        pct = h.bb_width_pct.values
        if not np.nanmin(pct[-k - 1:-1]) <= p["width_pct_max"]:
            return None
        close = frame["close"].values[-1]
        ratio = ctx.completed_volume_ratio(h)
        if ratio is None or ratio < p["volume_mult"]:
            return None
        if up and close > h.bb_upper.values[-1]:
            return 26, "CALL", frame["high"].values[-1], h.bb_mid.values[-1], ratio
        if not up and close < h.bb_lower.values[-1]:
            return 27, "PUT", frame["low"].values[-1], h.bb_mid.values[-1], ratio
        return None

    def f26(self, ctx, p, cache, market):
        found = self._explosion(ctx, p, True)
        if found:
            fid, direction, level, stop, ratio = found
            return self._det(fid, direction, "1h", level, self._strength(ratio, p["volume_mult"]), False,
                             stop_ref=stop, note="hourly squeeze release up")
        return None

    def f27(self, ctx, p, cache, market):
        found = self._explosion(ctx, p, False)
        if found:
            fid, direction, level, stop, ratio = found
            return self._det(fid, direction, "1h", level, self._strength(ratio, p["volume_mult"]), False,
                             stop_ref=stop, note="hourly squeeze release down")
        return None
