import numpy as np, pandas as pd
from src.core.config import load_config
from src.options.chain import OptionDay
from src.options.contract_selector import select_contract
from src.options.greeks import bs_price

CFG = load_config()
T0 = pd.Timestamp("2025-03-03 10:00")      # decision time

def build_day(strikes=(95, 100, 105), exp="2025-03-17", otype="C", vol=50, start="09:30", n_min=30, future_boost=False):
    rows = []
    mins = pd.date_range(f"2025-03-03 {start}", periods=int((T0 - pd.Timestamp(f"2025-03-03 {start}")).total_seconds() // 60) + n_min, freq="1min")
    for K in strikes:
        for ts in mins:
            Tm = (pd.Timestamp(exp + " 16:00") - ts).total_seconds() / (365 * 86400)
            px = float(bs_price(100., K, Tm, .04, 0.0, .3, otype == "C"))
            rows.append(dict(trade_date=ts.date(), ts_et=ts, contract_id=f"X{exp}{otype}{K}", expiration=pd.Timestamp(exp).date(),
                             strike=float(K), right=otype, volume=vol, high=px * 1.01, low=px * .99, vwap=px, count=5,
                             close=px, open=px))
    return pd.DataFrame(rows)

UND = pd.Series(100., index=pd.date_range("2025-03-03 09:31", "2025-03-03 16:00", freq="1min"))

def sel(df, direction="BULLISH", cfg=CFG):
    q = []; d = OptionDay(df, "start", q)
    return select_contract(d, T0, direction, 100., UND, cfg, "X")

def test_picks_delta_closest_to_target():
    s = sel(build_day())
    assert s.selected is not None and s.selected.strike == 100 and 0.45 <= abs(s.selected.delta_est) <= 0.65
    assert (s.candidates.status == "SELECTED").sum() == 1
    assert set(s.candidates[s.candidates.strike == 95].status) == {"delta_out_of_range"}   # ITM delta too high

def test_put_direction_uses_puts():
    s = sel(build_day(otype="P"), "BEARISH")
    assert s.selected is not None and s.selected.option_type == "PUT" and s.selected.delta_est < 0

def test_dte_window_enforced():
    assert sel(build_day(exp="2025-03-05")).reason == "no_contracts_in_dte_window"   # 2 DTE
    assert sel(build_day(exp="2025-05-30")).reason == "no_contracts_in_dte_window"

def test_volume_filter_uses_only_volume_up_to_t():
    low = build_day(vol=1)                                    # cum vol by 10:00 = 30 < 100
    assert sel(low).reason == "no_eligible_contract" and set(sel(low).candidates.status) == {"volume_below_min"}

def test_future_bars_do_not_change_selection():
    base = build_day(n_min=0); fut = build_day(n_min=60)
    a, b = sel(base), sel(fut)
    assert a.selected.contract_id == b.selected.contract_id and a.selected.last_price == b.selected.last_price
    assert a.selected.day_volume == b.selected.day_volume

def test_stale_trade_rejected():
    df = build_day(); df = df[df.ts_et < T0 - pd.Timedelta(minutes=20)]
    assert set(sel(df).candidates.status) == {"stale_trade"}
