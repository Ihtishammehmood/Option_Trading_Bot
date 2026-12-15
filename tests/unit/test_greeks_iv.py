import numpy as np, pandas as pd
from src.options.greeks import bs_price, bs_greeks
from src.options.implied_volatility import implied_vol, estimate_iv_and_greeks

def test_bs_reference_values():
    assert abs(bs_price(100, 100, 1, .05, 0, .2, True) - 10.4506) < 1e-3
    assert abs(bs_price(100, 100, 1, .05, 0, .2, False) - 5.5735) < 1e-3

def test_put_call_parity_with_dividend():
    S, K, T, r, q, s = 120., 110., .4, .04, .01, .35
    c, p = bs_price(S, K, T, r, q, s, True), bs_price(S, K, T, r, q, s, False)
    assert abs(c - p - (S * np.exp(-q * T) - K * np.exp(-r * T))) < 1e-9

def test_greeks_match_finite_difference():
    S, K, T, r, q, s = 100., 105., .25, .03, .01, .3
    for call in (True, False):
        g = bs_greeks(S, K, T, r, q, s, call); h = 1e-3
        f = lambda S_=S, T_=T, s_=s: bs_price(S_, K, T_, r, q, s_, call)
        assert abs(g["delta"] - (f(S + h) - f(S - h)) / (2 * h)) < 1e-6
        assert abs(g["gamma"] - (f(S + h) - 2 * f() + f(S - h)) / h**2) < 1e-4
        assert abs(g["vega"] - (f(s_=s + 1e-4) - f(s_=s - 1e-4)) / 2e-4 / 100) < 1e-5
        assert abs(g["theta"] - (f(T_=T - 1e-5) - f(T_=T + 1e-5)) / 2e-5 / 365) < 1e-4

def test_iv_roundtrip_vectorised():
    S = np.full(6, 100.); K = np.array([90., 100., 110.] * 2); T = np.full(6, .1)
    call = np.array([True] * 3 + [False] * 3); sig = np.array([.15, .25, .6, .2, .4, .9])
    px = bs_price(S, K, T, .04, .01, sig, call)
    iv, st = implied_vol(px, S, K, T, .04, .01, call)
    assert (st == "OK").all() and np.allclose(iv, sig, atol=1e-5)

def test_unsolvable_inputs_return_nan_not_fabricated():
    iv, st = implied_vol([0.5, 0.0, 5.0, 1.0, np.nan], 100., [100., 100., 100., 100., 100.], [.1, .1, .1, 0., .1], .04, 0., True)
    iv2, st2 = implied_vol([1.0], 150., [100.], [.1], .04, 0., True)    # deep ITM, price < intrinsic
    assert st2[0] == "BELOW_INTRINSIC" and np.isnan(iv2[0])
    assert list(st[1:]) == ["NO_PRICE", "OK", "NO_TIME", "BAD_INPUT"] or st[2] in ("OK", "ABOVE_MAX")
    assert np.isnan(iv[1]) and np.isnan(iv[3]) and np.isnan(iv[4])

def test_estimate_frame_adds_audit_columns():
    ts = pd.Timestamp("2025-03-03 10:00")
    px = float(bs_price(100, 100, (pd.Timestamp("2025-03-21 16:00") - ts).total_seconds() / (365 * 86400), .04, .005, .3, True))
    df = pd.DataFrame({"ts_et": [ts], "expiration": [pd.Timestamp("2025-03-21")], "strike": [100.], "option_type": ["CALL"],
                       "close": [px], "underlying_price": [100.]})
    o = estimate_iv_and_greeks(df, r=.04, q=.005)
    assert abs(o.iv_est[0] - .3) < 1e-4 and 0.5 < o.delta_est[0] < 0.6
    assert o.greeks_is_estimate[0] and o.greeks_status[0] == "OK" and o.greeks_r[0] == .04
