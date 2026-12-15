import numpy as np, pandas as pd
from src.indicators.trend import ema, session_vwap
from src.indicators.momentum import rsi, adx
from src.indicators.volatility import atr, true_range, historical_volatility
from src.indicators.volume import time_of_day_rvol
from src.indicators.price_levels import previous_day_levels, opening_range
from src.data.synchronization import resample_bars, align_higher_timeframe

def test_ema_matches_manual():
    s = pd.Series([1., 2, 3, 4, 5, 6])
    a, e = 2 / 4, [1.0]
    for x in s[1:]: e.append(a * x + (1 - a) * e[-1])
    out = ema(s, 3)
    assert np.isnan(out.iloc[:2]).all()
    assert np.allclose(out.iloc[2:], e[2:])

def test_rsi_bounds_and_extremes():
    assert rsi(pd.Series(np.arange(1., 60))).iloc[-1] == 100
    assert rsi(pd.Series(np.ones(60))).iloc[-1] == 50
    r = rsi(pd.Series(np.random.default_rng(1).normal(0, 1, 300).cumsum() + 100)).dropna()
    assert ((r >= 0) & (r <= 100)).all()

def test_rsi_wilder_reference():
    # classic Wilder/StockCharts example; first RSI(14) from SMA-seeded smoothing ~ 70.53
    p = pd.Series([44.34,44.09,44.15,43.61,44.33,44.83,45.10,45.42,45.84,46.08,45.89,46.03,45.61,46.28,46.28])
    assert abs(rsi(p, 14).iloc[-1] - 70.53) < 0.1

def test_atr_true_range_first_bar_uses_hl():
    h, l, c = pd.Series([10., 12]), pd.Series([9., 10]), pd.Series([9.5, 11])
    assert true_range(h, l, c).tolist() == [1.0, 2.5]

def test_adx_trending_high_flat_low():
    n = 120; x = np.arange(n, dtype=float)
    up = adx(pd.Series(x + 1), pd.Series(x), pd.Series(x + .5)).iloc[-1]
    rng = np.random.default_rng(3); c = 100 + np.sin(np.arange(n) / 2.0)
    flat = adx(pd.Series(c + .5), pd.Series(c - .5), pd.Series(c)).iloc[-1]
    assert up > 40 and flat < up

def test_hv_known_value():
    px = pd.Series(100 * np.exp(np.cumsum([0.01, -0.01] * 15)))
    hv = historical_volatility(px, 20).iloc[-1]
    assert abs(hv - np.std([0.01, -0.01] * 10, ddof=1) * np.sqrt(252)) < 0.02

def test_resample_5m_ohlcv_and_completeness(bars1m):
    b5 = resample_bars(bars1m, "5min")
    first = b5.iloc[0]; src = bars1m.iloc[:5]
    assert first.bar_start == pd.Timestamp("2025-01-02 09:30") and first.bar_end == first.bar_start + pd.Timedelta("5min")
    assert first.open == src.open.iloc[0] and first.close == src.close.iloc[-1]
    assert first.high == src.high.max() and first.low == src.low.min() and first.volume == src.volume.sum()
    assert b5.complete.all() and len(b5) == 78 * 30

def test_incomplete_bucket_flagged(bars1m):
    cut = bars1m.drop(bars1m.index[3])  # drop 09:33 minute only affects completeness? last minute present -> still complete
    cut = bars1m.iloc[:3]  # 09:30-09:32 only
    assert not resample_bars(cut, "5min").iloc[0].complete

def test_htf_no_lookahead(bars1m):
    b5, b15 = resample_bars(bars1m, "5min"), resample_bars(bars1m, "15min")
    b15["close_marker"] = b15["close"]
    m = align_higher_timeframe(b5, b15, ["close_marker"], "_15m")
    day1 = m[m.bar_start.dt.normalize() == "2025-01-02"].reset_index(drop=True)
    assert day1.loc[0:1, "close_marker_15m"].isna().all()            # 09:30/09:35 bars end 09:35/09:40 <09:45
    assert day1.loc[2, "close_marker_15m"] == b15.iloc[0].close     # bar ending 09:45 sees first 15m bar
    assert day1.loc[3, "close_marker_15m"] == b15.iloc[0].close     # still the OLD completed bar

def test_vwap_resets_daily(bars1m):
    b5 = resample_bars(bars1m, "5min"); v = session_vwap(b5)
    d2 = b5.bar_start.dt.normalize() == b5.bar_start.dt.normalize().unique()[1]
    first = b5[d2].iloc[0]
    assert abs(v[d2].iloc[0] - (first.high + first.low + first.close) / 3) < 1e-9

def test_rvol_excludes_current_day_and_warmup(bars1m):
    b5 = resample_bars(bars1m, "5min"); r = time_of_day_rvol(b5, 20, 10)
    days = b5.bar_start.dt.normalize()
    assert r[days == days.unique()[5]].isna().all()
    assert r[days == days.unique()[12]].notna().all()
    # manually verify one point
    d = days.unique()[15]; row = b5[(days == d)].index[10]
    slot_t = b5.loc[row, "bar_start"].time()
    cum = b5.groupby(days)["volume"].cumsum()
    prev = [cum[(days == pd.Timestamp(x)) & (b5.bar_start.dt.time == slot_t)].iloc[0] for x in days.unique()[:15]][-20:]
    assert abs(r[row] - cum[row] / np.mean(prev)) < 1e-9

def test_rvol_future_day_change_does_not_alter_past(bars1m):
    b5 = resample_bars(bars1m, "5min"); r1 = time_of_day_rvol(b5)
    mod = b5.copy(); last = mod.bar_start.dt.normalize() == mod.bar_start.dt.normalize().max()
    mod.loc[last, "volume"] *= 50
    r2 = time_of_day_rvol(mod)
    assert r1[~last].equals(r2[~last]) or np.allclose(r1[~last].fillna(-1), r2[~last].fillna(-1))

def test_pdh_pdl_and_opening_range(bars1m):
    b5 = resample_bars(bars1m, "5min"); lv = previous_day_levels(b5); orr = opening_range(b5, 15)
    days = b5.bar_start.dt.normalize(); d0, d1 = days.unique()[:2]
    assert lv[days == d0].isna().all().all()
    assert (lv[days == d1].pdh == b5[days == d0].high.max()).all()
    day1 = b5[days == d1]
    assert orr[days == d1].iloc[:3].isna().all().all()               # 09:30, 09:35, 09:40 bars: range not done
    assert orr[days == d1].iloc[3].or_high == day1.iloc[:3].high.max()
    assert orr[days == d1].iloc[3].or_low == day1.iloc[:3].low.min()
