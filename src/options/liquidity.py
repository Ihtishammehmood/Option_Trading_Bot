"""Liquidity filters. Bid/ask and open interest do not exist in the compiled data, so (a) the spec's spread/OI
filters are reported as UNAVAILABLE and (b) clearly-labelled trade-based PROXIES are applied instead."""
from __future__ import annotations
import numpy as np
import pandas as pd
from src.core.config import OptionsConfig


def liquidity_reasons(c: pd.DataFrame, o: OptionsConfig) -> pd.Series:
    """First failing liquidity gate per row ('' = pass). Expects last_price, day_volume, day_trades, win_high/low, last_vwap."""
    reason = pd.Series("", index=c.index, dtype=object)
    def gate(fail, name):
        nonlocal reason
        reason = reason.where(~(fail & (reason == "")), name)
    if o.oi_filter_enabled:
        gate(pd.Series(True, index=c.index), "open_interest_unavailable")
    if o.spread_filter_enabled:
        gate(pd.Series(True, index=c.index), "bid_ask_unavailable")
    gate(c["last_price"] < o.min_option_price, "below_min_option_price")
    gate(c["day_volume"] < o.minimum_volume, "volume_below_min")
    gate(c["day_trades"] < o.minimum_trade_count, "trade_count_below_min")
    rng = (c["win_high"] - c["win_low"]) / c["last_vwap"].replace(0, np.nan)
    gate(rng > o.recent_range_max_pct, "recent_range_proxy_too_wide")
    return reason
