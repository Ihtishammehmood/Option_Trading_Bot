"""Vectorised implied-volatility solver (bisection on the BSM price; monotonic in sigma => robust)."""
from __future__ import annotations
import numpy as np
import pandas as pd
from src.options.greeks import bs_price, bs_greeks, PRICING_MODEL

SIGMA_LO, SIGMA_HI = 1e-4, 5.0
YEAR_SECONDS = 365.0 * 86400.0


def implied_vol(price, S, K, T, r, q, is_call, tol: float = 1e-6, max_iter: int = 80):
    """Return (iv, status). status in {OK, NO_PRICE, NO_TIME, BELOW_INTRINSIC, ABOVE_MAX, BAD_INPUT}.
    Never returns a value for unsolvable inputs (NaN instead) - nothing is fabricated."""
    price, S, K, T = (np.asarray(x, dtype=float) for x in (price, S, K, T))
    is_call = np.asarray(is_call, dtype=bool)
    price, S, K, T, is_call = np.broadcast_arrays(price, S, K, T, is_call)
    iv = np.full(price.shape, np.nan)
    status = np.full(price.shape, "OK", dtype=object)
    bad = ~np.isfinite(price + S + K + T) | (S <= 0) | (K <= 0)
    status[bad] = "BAD_INPUT"
    status[~bad & (price <= 0)] = "NO_PRICE"
    status[~bad & (T <= 0)] = "NO_TIME"
    ok = status == "OK"
    Tm = np.where(ok, T, 1.0)
    fwd_intr = np.where(is_call, S * np.exp(-q * Tm) - K * np.exp(-r * Tm), K * np.exp(-r * Tm) - S * np.exp(-q * Tm))
    status[ok & (price < np.maximum(fwd_intr, 0) - 1e-9)] = "BELOW_INTRINSIC"
    ok = status == "OK"
    if not ok.any():
        return iv, status
    hi_price = bs_price(S, K, np.where(ok, T, 1.0), r, q, SIGMA_HI, is_call)
    status[ok & (price > hi_price)] = "ABOVE_MAX"
    ok = status == "OK"
    lo, hi = np.full(price.shape, SIGMA_LO), np.full(price.shape, SIGMA_HI)
    Tn = np.where(ok, T, 1.0)
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        too_high = bs_price(S, K, Tn, r, q, mid, is_call) > price
        hi = np.where(too_high, mid, hi)
        lo = np.where(too_high, lo, mid)
        if np.nanmax(np.where(ok, hi - lo, 0)) < tol:
            break
    iv[ok] = (0.5 * (lo + hi))[ok]
    return iv, status


def time_to_expiry_years(now_et: pd.Series, expiration: pd.Series, expiry_time: str = "16:00") -> np.ndarray:
    """Years from `now_et` (naive ET) to expiration at `expiry_time` ET (default: 16:00 PM-settled).
    NOTE: some index options (e.g. SPX monthlies) settle AM - metadata-dependent, configure per root."""
    exp = pd.to_datetime(expiration) + pd.Timedelta(hours=int(expiry_time[:2]), minutes=int(expiry_time[3:]))
    return ((exp - pd.to_datetime(now_et)).dt.total_seconds() / YEAR_SECONDS).to_numpy()


def estimate_iv_and_greeks(df: pd.DataFrame, r: float, q: float, price_col: str = "close",
                           expiry_time: str = "16:00") -> pd.DataFrame:
    """Add estimated IV/Greeks + audit columns to option rows.

    Required columns: ts_et (naive ET, option bar timestamp), underlying_price (same-timestamp join),
    strike, expiration, option_type, `price_col`. Adds: iv_est, delta_est, gamma_est, theta_est, vega_est,
    greeks_status, greeks_method, greeks_r, greeks_q, greeks_price_col, greeks_is_estimate.
    """
    out = df.copy()
    T = time_to_expiry_years(out["ts_et"], out["expiration"], expiry_time)
    is_call = (out["option_type"] == "CALL").to_numpy()
    iv, status = implied_vol(out[price_col], out["underlying_price"], out["strike"], T, r, q, is_call)
    out["iv_est"], out["greeks_status"] = iv, status
    ok = status == "OK"
    for k in ("delta", "gamma", "theta", "vega"):
        out[f"{k}_est"] = np.nan
    if ok.any():
        g = bs_greeks(out["underlying_price"].to_numpy()[ok], out["strike"].to_numpy()[ok], T[ok], r, q, iv[ok], is_call[ok])
        for k, v in g.items():
            out.loc[ok, f"{k}_est"] = v
    out["greeks_method"] = PRICING_MODEL + "+bisection-IV"
    out["greeks_r"], out["greeks_q"], out["greeks_price_col"] = r, q, price_col
    out["greeks_is_estimate"] = True
    return out
