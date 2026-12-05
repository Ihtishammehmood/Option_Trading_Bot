"""Price structure: swing pivots, trendlines, horizontal support and resistance, triangles, cup and handle.

The loop-heavy parts (pivots, trendline validity) are compiled with numba when [indicators] use_numba is true.
Levels are always computed from completed bars only (the caller passes completed bars), so a level never uses the
bar that is testing it.
"""

import logging

import numpy as np

logger = logging.getLogger("patterns")


def _pivots_high(high, left, right):
    n = high.shape[0]
    out = np.zeros(n, dtype=np.bool_)
    for i in range(left, n - right):
        value = high[i]
        ok = True
        for j in range(i - left, i + right + 1):
            if j != i and high[j] > value:
                ok = False
                break
        out[i] = ok
    return out


def _pivots_low(low, left, right):
    n = low.shape[0]
    out = np.zeros(n, dtype=np.bool_)
    for i in range(left, n - right):
        value = low[i]
        ok = True
        for j in range(i - left, i + right + 1):
            if j != i and low[j] < value:
                ok = False
                break
        out[i] = ok
    return out


def _line_ok(close, i1, y1, i2, y2, tolerance, above):
    """Closes between the two pivots stay below the line (resistance, above=True) or above it (support)."""
    slope = (y2 - y1) / (i2 - i1)
    for k in range(i1 + 1, i2):
        line = y1 + slope * (k - i1)
        if above:
            if close[k] > line + tolerance:
                return False
        else:
            if close[k] < line - tolerance:
                return False
    return True


_IMPL = {"high": _pivots_high, "low": _pivots_low, "line_ok": _line_ok}


def enable_numba(enabled):
    """Compile the loops with numba (cache=True so the compile happens once per machine)."""
    global _IMPL
    if not enabled:
        return False
    try:
        from numba import njit
        _IMPL = {"high": njit(cache=True)(_pivots_high), "low": njit(cache=True)(_pivots_low),
                 "line_ok": njit(cache=True)(_line_ok)}
        sample = np.arange(30, dtype=np.float64)
        _IMPL["high"](sample, 3, 3)
        _IMPL["low"](sample, 3, 3)
        _IMPL["line_ok"](sample, 1, 1.0, 5, 5.0, 0.1, True)
        logger.info("numba enabled for pivot and trendline loops")
        return True
    except Exception as exc:
        logger.warning("numba not used (%s); running the same loops in plain Python", exc)
        _IMPL = {"high": _pivots_high, "low": _pivots_low, "line_ok": _line_ok}
        return False


def pivot_highs(high, left, right):
    return _IMPL["high"](np.asarray(high, dtype=np.float64), int(left), int(right))


def pivot_lows(low, left, right):
    return _IMPL["low"](np.asarray(low, dtype=np.float64), int(left), int(right))


class Line:
    def __init__(self, i1, y1, i2, y2):
        self.i1, self.y1, self.i2, self.y2 = int(i1), float(y1), int(i2), float(y2)
        self.slope = (self.y2 - self.y1) / float(self.i2 - self.i1)

    def at(self, index):
        return self.y1 + self.slope * (index - self.i1)


def trendline(frame, kind, left, right, lookback, tolerance, slope_rule):
    """Most recent valid line through two swing points in the last `lookback` completed bars.
    kind: 'resistance' (through pivot highs) or 'support' (through pivot lows).
    slope_rule: 'down', 'up', 'any' (non-flat), or 'all'."""
    if len(frame) < left + right + 10:
        return None
    part = frame.iloc[-lookback:] if len(frame) > lookback else frame
    offset = len(frame) - len(part)
    high = part["high"].values.astype(np.float64)
    low = part["low"].values.astype(np.float64)
    close = part["close"].values.astype(np.float64)
    if kind == "resistance":
        flags = pivot_highs(high, left, right)
        prices = high
    else:
        flags = pivot_lows(low, left, right)
        prices = low
    idx = np.nonzero(flags)[0]
    if len(idx) < 2:
        return None
    for b in range(len(idx) - 1, 0, -1):
        for a in range(b - 1, -1, -1):
            i1, i2 = idx[a], idx[b]
            y1, y2 = prices[i1], prices[i2]
            if slope_rule == "down" and not y2 < y1:
                continue
            if slope_rule == "up" and not y2 > y1:
                continue
            if slope_rule == "any" and y2 == y1:
                continue
            if _IMPL["line_ok"](close, int(i1), float(y1), int(i2), float(y2), float(tolerance),
                                kind == "resistance"):
                return Line(i1 + offset, y1, i2 + offset, y2)
    return None


def horizontal_levels(frame, kind, left, right, lookback, tolerance, min_touches):
    """Clusters of swing highs (resistance) or swing lows (support) within `tolerance` price units."""
    if len(frame) < left + right + 10:
        return []
    part = frame.iloc[-lookback:] if len(frame) > lookback else frame
    if kind == "resistance":
        values = part["high"].values.astype(np.float64)
        flags = pivot_highs(values, left, right)
    else:
        values = part["low"].values.astype(np.float64)
        flags = pivot_lows(values, left, right)
    points = sorted(values[flags].tolist())
    levels = []
    cluster = []
    for price in points:
        if cluster and price - cluster[0] > tolerance:
            if len(cluster) >= min_touches:
                levels.append((float(np.mean(cluster)), len(cluster)))
            cluster = []
        cluster.append(price)
    if len(cluster) >= min_touches:
        levels.append((float(np.mean(cluster)), len(cluster)))
    return levels


def triangle(frame, lookback, left, right, tolerance, flat_slope):
    """Converging lines over the last `lookback` bars: top falling or flat, bottom rising or flat, not both flat,
    and the range narrowing. Returns (top_line, bottom_line) or None."""
    top = trendline(frame, "resistance", left, right, lookback, tolerance, "all")
    bottom = trendline(frame, "support", left, right, lookback, tolerance, "all")
    if top is None or bottom is None:
        return None
    if top.slope > flat_slope or bottom.slope < -flat_slope:
        return None
    if abs(top.slope) <= flat_slope and abs(bottom.slope) <= flat_slope:
        return None
    start = min(top.i1, bottom.i1)
    end = len(frame) - 1
    if top.at(end) - bottom.at(end) >= top.at(start) - bottom.at(start):
        return None
    return top, bottom


def cup_and_handle(frame, cup_bars, handle_bars, min_depth, max_depth, rim_tolerance, handle_max_retrace):
    """Cup: left rim high in the first fifth of the cup window, bottom depth between min and max, right rim within
    rim_tolerance of the left rim. Handle: the last `handle_bars` pull back at most handle_max_retrace of the cup depth
    and stay in the upper half of the cup. Returns the handle high (breakout level) and details, or None."""
    need = cup_bars + handle_bars
    if len(frame) < need + 1:
        return None
    window = frame.iloc[-need:]
    cup = window.iloc[:cup_bars]
    handle = window.iloc[cup_bars:]
    fifth = max(3, cup_bars // 5)
    left_rim = float(cup["high"].iloc[:fifth].max())
    right_rim = float(cup["high"].iloc[-fifth:].max())
    bottom = float(cup["low"].min())
    if left_rim <= 0:
        return None
    depth = (left_rim - bottom) / left_rim
    if depth < min_depth or depth > max_depth:
        return None
    if abs(right_rim - left_rim) / left_rim > rim_tolerance:
        return None
    bottom_pos = int(np.argmin(cup["low"].values))
    if bottom_pos < fifth or bottom_pos > cup_bars - fifth:
        return None
    handle_high = float(handle["high"].max())
    handle_low = float(handle["low"].min())
    cup_depth_abs = left_rim - bottom
    if (right_rim - handle_low) > handle_max_retrace * cup_depth_abs:
        return None
    if handle_low < bottom + 0.5 * cup_depth_abs:
        return None
    return {"level": handle_high, "left_rim": left_rim, "bottom": bottom, "depth": depth}
