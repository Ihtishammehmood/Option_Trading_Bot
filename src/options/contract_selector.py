"""Historical contract selection using only information available at the decision timestamp."""
from __future__ import annotations
from dataclasses import dataclass, field
import numpy as np
import pandas as pd
from src.core.config import AppConfig
from src.options.chain import OptionDay
from src.options.contract_metadata import dividend_yield, expiry_time
from src.options.implied_volatility import estimate_iv_and_greeks
from src.options.liquidity import liquidity_reasons


@dataclass
class Selection:
    selected: pd.Series | None
    candidates: pd.DataFrame = field(default_factory=pd.DataFrame)
    reason: str = ""


def _rank_and_mark(snap: pd.DataFrame, elig: pd.Series, o, range_pct: pd.Series, range_norm: float) -> pd.Series:
    """Shared ranking (backtest AND live): delta distance, liquidity-range/spread, volume, DTE preference, IV vs median.
    Marks status SELECTED / eligible_not_best in-place and returns the best row."""
    e = snap[elig]
    w = o.ranking_weights
    half = max((o.maximum_delta - o.minimum_delta) / 2, 1e-9)
    rng = range_pct[elig] / max(range_norm, 1e-9)
    vol_s = 1 - np.log1p(e["day_volume"]) / np.log1p(e["day_volume"].max() + 1)
    dte_s = (e["dte"] - o.preferred_dte).abs() / max(o.maximum_dte - o.minimum_dte, 1)
    iv_s = ((e["iv_est"] - e["iv_est"].median()) / max(e["iv_est"].median(), 1e-9)).clip(0, 1)
    score = (w["delta"] * (e["delta_est"].abs() - o.preferred_delta).abs() / half + w["range"] * rng +
             w["volume"] * vol_s + w["dte"] * dte_s + w["iv"] * iv_s)
    snap["score"] = np.nan
    snap.loc[elig, "score"] = score
    idx = score.idxmin()
    best = snap.loc[idx].copy()
    snap.loc[idx, "status"] = "SELECTED"
    snap.loc[elig & (snap["status"] == ""), "status"] = "eligible_not_best"
    best["status"] = "SELECTED"
    return best


def select_contract(day: OptionDay, t: pd.Timestamp, direction: str, spot: float, underlying_1m_close: pd.Series,
                    cfg: AppConfig, symbol: str) -> Selection:
    """Pick the best CALL (bullish) / PUT (bearish) contract at decision time t.

    underlying_1m_close: Series indexed by 1m bar_end (ET naive) used to price the underlying at each option's
    last-trade time (never later than that trade).
    """
    o = cfg.options
    otype = "CALL" if direction == "BULLISH" else "PUT"
    snap = day.snapshot(t, otype, o.minimum_dte, o.maximum_dte, o.max_trade_staleness_minutes, spot)
    if snap.empty:
        return Selection(None, snap, "no_contracts_in_dte_window")
    age = (t - snap["last_bar_end"]).dt.total_seconds() / 60.0
    snap["trade_age_min"] = age
    snap["status"] = ""
    snap.loc[age > o.max_trade_staleness_minutes, "status"] = "stale_trade"
    liq = liquidity_reasons(snap, o)
    snap["status"] = snap["status"].where(snap["status"] != "", liq)

    fresh = snap["status"] == ""
    for c in ("underlying_price", "iv_est", "delta_est", "gamma_est", "theta_est", "vega_est", "greeks_status"):
        snap[c] = np.nan if c != "greeks_status" else ""
    if fresh.any():
        f = snap[fresh].copy()
        f["ts_et"] = f["last_bar_end"]
        f["underlying_price"] = underlying_1m_close.reindex(f["ts_et"], method="ffill").to_numpy()
        f["close"] = f["last_price"]
        g = estimate_iv_and_greeks(f, cfg.specs.risk_free_rate, dividend_yield(cfg, symbol), "close", expiry_time(cfg, symbol))
        for c in ("underlying_price", "iv_est", "delta_est", "gamma_est", "theta_est", "vega_est", "greeks_status"):
            snap.loc[fresh, c] = g[c].to_numpy()
        snap.loc[fresh & (snap["greeks_status"] != "OK"), "status"] = "greeks_" + snap["greeks_status"].astype(str)
    ok = snap["status"] == ""
    snap.loc[ok & (snap["iv_est"] > o.max_iv), "status"] = "iv_out_of_range"
    ok = snap["status"] == ""
    ad = snap["delta_est"].abs()
    snap.loc[ok & ((ad < o.minimum_delta) | (ad > o.maximum_delta)), "status"] = "delta_out_of_range"
    elig = snap["status"] == ""
    if not elig.any():
        return Selection(None, snap, "no_eligible_contract")

    rng_pct = ((snap["win_high"] - snap["win_low"]) / snap["last_vwap"]).fillna(0)
    best = _rank_and_mark(snap, elig, o, rng_pct, o.recent_range_max_pct)
    return Selection(best, snap.sort_values("score"), "")
