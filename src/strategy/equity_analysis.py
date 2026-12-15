"""Builds the causal 5-minute feature frame for one symbol (shared by backtest and live)."""
from __future__ import annotations
import numpy as np
import pandas as pd
from src.core.config import AppConfig
from src.core.timestamps import parse_hhmm
from src.data.synchronization import resample_bars, align_higher_timeframe
from src.indicators.trend import ema, session_vwap
from src.indicators.momentum import rsi, adx
from src.indicators.volatility import atr
from src.indicators.volume import time_of_day_rvol
from src.indicators.price_levels import previous_day_levels, opening_range

HTF_EMAS = sorted({9, 20, 21, 50})


def _htf_with_emas(bars1m: pd.DataFrame, freq: str, periods: list[int]) -> pd.DataFrame:
    h = resample_bars(bars1m, freq)
    h = h[h["complete"]].reset_index(drop=True)
    for p in periods:
        h[f"ema{p}"] = ema(h["close"], p)
    return h


def build_features(bars1m: pd.DataFrame, cfg: AppConfig) -> pd.DataFrame:
    """Return COMPLETED 5m bars with indicators. Every value at row i uses data with time <= bar_end[i].

    EMAs on 15m/1h bars are attached only once those bars are complete (see align_higher_timeframe).
    """
    ind, entry = cfg.strategy.indicators, cfg.strategy.entry
    b5 = resample_bars(bars1m, "5min")
    b5 = b5[b5["complete"]].reset_index(drop=True)
    b5["vwap"] = session_vwap(b5)
    b5["rsi"] = rsi(b5["close"], ind.rsi_period)
    b5["adx"] = adx(b5["high"], b5["low"], b5["close"], ind.adx_period)
    b5["atr"] = atr(b5["high"], b5["low"], b5["close"], ind.atr_period)
    b5["rvol"] = time_of_day_rvol(b5, ind.rvol_lookback_sessions, ind.rvol_min_sessions)
    b5[["pdh", "pdl"]] = previous_day_levels(b5)
    b5[["or_high", "or_low"]] = opening_range(b5, entry.opening_range_minutes)
    h15 = _htf_with_emas(bars1m, "15min", HTF_EMAS)
    cols15 = ["close"] + [f"ema{p}" for p in HTF_EMAS]
    h1 = _htf_with_emas(bars1m, "60min", [21])
    out = align_higher_timeframe(b5, h15, cols15, "_15m")
    out = align_higher_timeframe(out, h1, ["close", "ema21"], "_1h")
    return out.sort_values("bar_end").reset_index(drop=True)
