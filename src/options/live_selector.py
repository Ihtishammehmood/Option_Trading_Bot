"""Live contract selection on a QUOTE-level chain (ThetaData snapshot): applies the spec filters exactly
(spread %, quote age, open interest, volume, delta band) and then the SAME ranking as the backtest."""
from __future__ import annotations
import numpy as np
import pandas as pd
from src.core.config import AppConfig
from src.options.contract_metadata import dividend_yield, expiry_time
from src.options.contract_selector import Selection, _rank_and_mark
from src.options.implied_volatility import estimate_iv_and_greeks

CHAIN_COLS = ["contract_id", "expiration", "strike", "option_type", "bid", "ask", "volume", "open_interest", "implied_volatility",
              "delta", "gamma", "theta", "vega", "underlying_price", "quote_timestamp"]


def select_contract_live(chain: pd.DataFrame, now_et: pd.Timestamp, direction: str, spot: float, cfg: AppConfig, symbol: str,
                         max_quote_age_seconds: float | None = None, max_moneyness: float = 0.30,
                         rate: float | None = None, div_yield: float | None = None) -> Selection:
    """`quote_timestamp` and `now_et` are naive exchange time. Nothing is invented: missing OI/volume => rejected as unavailable."""
    o = cfg.options
    age_limit = o.maximum_quote_age_seconds if max_quote_age_seconds is None else max_quote_age_seconds
    otype = "CALL" if direction == "BULLISH" else "PUT"
    c = chain[chain["option_type"] == otype].copy()
    if c.empty:
        return Selection(None, c, "no_contracts_of_type")
    c["expiration"] = pd.to_datetime(c["expiration"])
    c["dte"] = (c["expiration"] - now_et.normalize()).dt.days
    c = c[(c["dte"] >= o.minimum_dte) & (c["dte"] <= o.maximum_dte)]
    if spot:
        c = c[(c["strike"] / spot - 1).abs() <= max_moneyness]
    if c.empty:
        return Selection(None, c, "no_contracts_in_dte_window")
    c = c.reset_index(drop=True)
    c["status"] = ""
    def gate(mask, name):
        c.loc[mask & (c["status"] == ""), "status"] = name
    bid, ask = c["bid"], c["ask"]
    gate(bid.isna() | ask.isna() | (bid <= 0) | (ask <= 0) | (ask < bid), "invalid_quote")
    c["mid"] = (bid + ask) / 2
    c["quote_age_s"] = (now_et - pd.to_datetime(c["quote_timestamp"])).dt.total_seconds()
    gate(c["quote_age_s"].isna() | (c["quote_age_s"] > age_limit) | (c["quote_age_s"] < -2), "stale_quote")
    c["spread_pct"] = (ask - bid) / c["mid"]
    gate(c["spread_pct"] > o.maximum_spread_percentage, "spread_too_wide")
    gate(c["open_interest"].isna(), "open_interest_unavailable")
    gate(c["open_interest"] < o.minimum_open_interest, "open_interest_below_min")
    gate(c["volume"].isna(), "volume_unavailable")
    gate(c["volume"] < o.minimum_volume, "volume_below_min")
    gate(c["mid"] < o.min_option_price, "below_min_option_price")
    # Greeks: provider values preferred; BSM estimate only as a labelled fallback
    c["greeks_source"] = "PROVIDER"
    for k in ("iv_est", "delta_est", "gamma_est", "theta_est", "vega_est"):
        c[k] = np.nan
    prov = c["delta"].notna() & c["implied_volatility"].notna()
    c.loc[prov, "iv_est"], c.loc[prov, "delta_est"] = c.loc[prov, "implied_volatility"], c.loc[prov, "delta"]
    c.loc[prov, "gamma_est"], c.loc[prov, "theta_est"], c.loc[prov, "vega_est"] = c.loc[prov, "gamma"], c.loc[prov, "theta"], c.loc[prov, "vega"]
    need = ~prov & (c["status"] == "")
    if need.any():
        f = c[need].copy()
        f["ts_et"] = now_et; f["close"] = f["mid"]
        g = estimate_iv_and_greeks(f, cfg.specs.risk_free_rate if rate is None else rate,
                                   dividend_yield(cfg, symbol) if div_yield is None else div_yield, "close", expiry_time(cfg, symbol))
        for k in ("iv_est", "delta_est", "gamma_est", "theta_est", "vega_est"):
            c.loc[need, k] = g[k].to_numpy()
        c.loc[need, "greeks_source"] = "ESTIMATE(BSM)"
        bad = need & c["delta_est"].isna()
        gate(bad, "greeks_unavailable")
    gate(c["delta_est"].isna(), "greeks_unavailable")
    gate(c["iv_est"] > o.max_iv, "iv_out_of_range")
    ad = c["delta_est"].abs()
    gate((ad < o.minimum_delta) | (ad > o.maximum_delta), "delta_out_of_range")
    elig = c["status"] == ""
    if not elig.any():
        return Selection(None, c, "no_eligible_contract")
    c["day_volume"] = c["volume"]
    best = _rank_and_mark(c, elig, o, c["spread_pct"].fillna(0), o.maximum_spread_percentage)
    return Selection(best, c.sort_values("score"), "")
