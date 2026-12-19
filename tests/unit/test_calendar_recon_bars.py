import numpy as np, pandas as pd
from datetime import date, time
from src.live.scheduler import MarketCalendar
from src.live.bar_store import BarStore
from src.data.reconciliation import reconcile_spot, is_fresh, reconcile_levels

CAL = MarketCalendar()

def test_market_holidays_2025_2026():
    closed = ["2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
              "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25"]
    for d in closed:
        assert not CAL.is_trading_day(date.fromisoformat(d)), d
    for d in ["2026-12-21", "2026-12-24", "2026-07-02", "2025-07-03", "2026-11-27"]:
        assert CAL.is_trading_day(date.fromisoformat(d)), d
    assert not CAL.is_trading_day(date(2026, 12, 19))                       # Saturday

def test_early_closes():
    assert CAL.early_close(date(2026, 11, 27)) == time(13, 0) and CAL.early_close(date(2026, 12, 24)) == time(13, 0)
    assert CAL.early_close(date(2025, 7, 3)) == time(13, 0) and CAL.early_close(date(2026, 7, 2)) is None
    assert CAL.session(date(2026, 11, 27))[1].hour == 13

def test_dst_changes_utc_session_times():
    assert CAL.session(date(2026, 3, 6))[0].tz_convert("UTC").hour == 14 and CAL.session(date(2026, 3, 9))[0].tz_convert("UTC").hour == 13
    assert CAL.session(date(2026, 10, 30))[0].tz_convert("UTC").hour == 13 and CAL.session(date(2026, 11, 2))[0].tz_convert("UTC").hour == 14

def test_config_closures_and_boundaries():
    c = MarketCalendar(extra_closures=["2026-12-22"], early_closes={"2026-12-23": "12:00"})
    assert not c.is_trading_day(date(2026, 12, 22)) and c.session(date(2026, 12, 23))[1].hour == 12
    now = pd.Timestamp("2026-12-21 15:07:30", tz="UTC")                       # 10:07:30 ET
    assert CAL.previous_boundary(now) == pd.Timestamp("2026-12-21 10:05") and CAL.is_open(now)
    assert CAL.next_boundary(now) == pd.Timestamp("2026-12-21 15:10", tz="UTC")
    assert CAL.previous_boundary(pd.Timestamp("2026-12-21 14:31", tz="UTC")) is None        # 09:31 ET: no complete 5m bar
    sat = pd.Timestamp("2026-12-19 15:00", tz="UTC"); assert not CAL.is_open(sat)
    assert CAL.next_boundary(sat) == pd.Timestamp("2026-12-21 14:35", tz="UTC")

def test_spot_reconciliation_rules():
    assert reconcile_spot(100.0, 100.05, 15).status == "OK"
    r = reconcile_spot(100.0, 100.5, 15); assert r.status == "DISCREPANCY" and not r.safe and r.source == "ibkr"
    assert reconcile_spot(100.0, None, 15).status == "SINGLE_SOURCE" and reconcile_spot(100.0, None, 15).safe
    assert not reconcile_spot(100.0, None, 15, require_both=True).safe and reconcile_spot(None, None, 15).status == "NO_DATA"

def test_freshness_and_level_checks():
    now = pd.Timestamp("2026-12-21 15:00", tz="UTC")
    assert is_fresh(now - pd.Timedelta(seconds=30), now, 60) and not is_fresh(now - pd.Timedelta(seconds=90), now, 60) and not is_fresh(None, now, 60)
    assert not is_fresh(now + pd.Timedelta(seconds=60), now, 60)                 # timestamps from the future are suspicious
    assert reconcile_levels(100, 90, 100.05, 90.0) == [] and len(reconcile_levels(100, 90, 101, 90)) == 1

def bars(start, n, price=100.0):
    idx = pd.date_range(start, periods=n, freq="1min")
    return pd.DataFrame({"bar_start": idx, "open": price, "high": price + .1, "low": price - .1, "close": price, "volume": 100.0})

def test_bar_store_merge_dedup_order_revision_and_partial_bar():
    s = BarStore()
    r = s.merge("X", bars("2026-12-21 09:30", 10)); assert r.added == 10
    r = s.merge("X", bars("2026-12-21 09:35", 10), now_et=pd.Timestamp("2026-12-21 09:44:30"))     # last bar (09:44) still forming
    assert r.added == 4 and s.last_bar_end("X") == pd.Timestamp("2026-12-21 09:44") and r.duplicates == 5
    rev = bars("2026-12-21 09:40", 2, price=105.0)
    r = s.merge("X", rev); assert r.revised == 2 and r.out_of_order == 2 and s.frames["X"].close.iloc[10] == 105.0
    assert s.frames["X"].bar_start.is_monotonic_increasing and not s.frames["X"].bar_start.duplicated().any()
    bad = bars("2026-12-21 09:50", 3); bad.loc[1, "high"] = 50
    assert s.merge("X", bad).invalid == 1
    assert len(s.frame("X", up_to=pd.Timestamp("2026-12-21 09:35"))) == 5

def test_bar_store_gap_detection_and_cache(tmp_path):
    s = BarStore(str(tmp_path))
    b = bars("2026-12-21 09:30", 30).drop(index=[10, 11, 12]); s.merge("X", b)
    assert s.missing_minutes("X", pd.Timestamp("2026-12-21 09:30"), pd.Timestamp("2026-12-21 10:00")) == 3
    s.save("X"); s2 = BarStore(str(tmp_path)); assert s2.load_cache("X") and len(s2.frames["X"]) == 27
