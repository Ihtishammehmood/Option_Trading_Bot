"""Black-Scholes-Merton (European, continuous dividend yield) price and analytic Greeks.

ESTIMATES ONLY: equity options are American-style and inputs are last-trade based, so results are
approximations and must never be presented as exchange/provider Greeks.
Units: theta per CALENDAR DAY, vega per 1 volatility point (0.01), rho omitted.
"""
from __future__ import annotations
import numpy as np
from scipy.special import ndtr

PRICING_MODEL = "BSM-European-continuous-dividend"


def _d1d2(S, K, T, r, q, sigma):
    sqrtT = np.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma**2) * T) / (sigma * sqrtT)
    return d1, d1 - sigma * sqrtT


def bs_price(S, K, T, r, q, sigma, is_call):
    S, K, T, sigma = (np.asarray(x, dtype=float) for x in (S, K, T, sigma))
    is_call = np.asarray(is_call, dtype=bool)
    d1, d2 = _d1d2(S, K, T, r, q, sigma)
    df_r, df_q = np.exp(-r * T), np.exp(-q * T)
    call = S * df_q * ndtr(d1) - K * df_r * ndtr(d2)
    put = K * df_r * ndtr(-d2) - S * df_q * ndtr(-d1)
    return np.where(is_call, call, put)


def bs_greeks(S, K, T, r, q, sigma, is_call) -> dict[str, np.ndarray]:
    S, K, T, sigma = (np.asarray(x, dtype=float) for x in (S, K, T, sigma))
    is_call = np.asarray(is_call, dtype=bool)
    d1, d2 = _d1d2(S, K, T, r, q, sigma)
    pdf = np.exp(-0.5 * d1**2) / np.sqrt(2 * np.pi)
    df_r, df_q, sqrtT = np.exp(-r * T), np.exp(-q * T), np.sqrt(T)
    delta = np.where(is_call, df_q * ndtr(d1), -df_q * ndtr(-d1))
    gamma = df_q * pdf / (S * sigma * sqrtT)
    vega = S * df_q * pdf * sqrtT / 100.0
    common = -S * df_q * pdf * sigma / (2 * sqrtT)
    theta_call = common - r * K * df_r * ndtr(d2) + q * S * df_q * ndtr(d1)
    theta_put = common + r * K * df_r * ndtr(-d2) - q * S * df_q * ndtr(-d1)
    theta = np.where(is_call, theta_call, theta_put) / 365.0
    return {"delta": delta, "gamma": gamma, "theta": theta, "vega": vega}
