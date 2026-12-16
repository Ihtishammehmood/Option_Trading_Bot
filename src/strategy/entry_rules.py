"""CALL/PUT entry rules + rejection reasons (shared by backtest and live; operates on completed bars)."""
from __future__ import annotations
import numpy as np
import pandas as pd
from src.core.config import AppConfig
from src.core.timestamps import parse_hhmm

REQUIRED = ["ema9_15m", "ema21_15m", "ema50_15m", "close_15m", "vwap", "rsi", "adx", "atr"]


def _breakouts(f: pd.DataFrame, prev_close: pd.Series, up: bool) -> tuple[pd.Series, pd.Series, pd.Series]:
    c = f["close"]
    levels = {"PDH": f["pdh"], "ORH": f["or_high"]} if up else {"PDL": f["pdl"], "ORL": f["or_low"]}
    trig, lvls = {}, {}
    for name, lv in levels.items():
        crossed = (c > lv) & (prev_close <= lv) if up else (c < lv) & (prev_close >= lv)
        trig[name] = crossed.fillna(False)
        lvls[name] = lv.where(trig[name])
    t = pd.DataFrame(trig); l = pd.DataFrame(lvls)
    any_t = t.any(axis=1)
    level = l.max(axis=1) if up else l.min(axis=1)
    etype = t.apply(lambda r: "+".join(k for k, v in r.items() if v), axis=1)
    return any_t, level, etype


def evaluate_entries(f: pd.DataFrame, cfg: AppConfig) -> pd.DataFrame:
    """One row per breakout EVENT (CALL or PUT) with `valid` and `reason` (first failed gate or '').

    `f` must carry the feature columns plus `regime`. The 'previous completed candle did not already close
    beyond the same level' rule is enforced inside the breakout trigger (prev_close vs same level).
    """
    e = cfg.strategy.entry
    prev_close = f["close"].shift(1)
    init_ok = f[REQUIRED].notna().all(axis=1)
    mins = f["bar_end"].dt.hour * 60 + f["bar_end"].dt.minute
    in_window = mins <= parse_hhmm(e.last_entry_time)
    rvol = f["rvol"]
    if e.rvol_missing_policy == "skip_check":
        rvol_ok = rvol.isna() | (rvol >= e.minimum_rvol)
        rvol_reason = "rvol_below_min"
    else:
        rvol_ok = rvol.notna() & (rvol >= e.minimum_rvol)
        rvol_reason = np.where(rvol.isna(), "rvol_unavailable", "rvol_below_min")
    events = []
    for direction, up in (("BULLISH", True), ("BEARISH", False)):
        trig, level, etype = _breakouts(f, prev_close, up)
        s = 1 if up else -1
        gates = [
            ("indicators_not_initialized", init_ok),
        ]
        if e.regime_filter_enabled:
            gates.append(("regime_not_" + direction.lower(), f["regime"] == direction))
        gates.extend([
            ("equity_trend_not_" + direction.lower(),
             (s * (f["close_15m"] - f["ema21_15m"]) > 0) & (s * (f["close_15m"] - f["ema50_15m"]) > 0) &
             (s * (f["ema9_15m"] - f["ema21_15m"]) > 0)),
            ("vwap_not_confirmed", s * (f["close"] - f["vwap"]) > 0),
            ("rsi_not_confirmed", (f["rsi"] > e.bullish_rsi) if up else (f["rsi"] < e.bearish_rsi)),
            ("adx_below_min", f["adx"] >= e.minimum_adx),
            (None, rvol_ok),
            ("outside_entry_window", in_window),
        ])
        reason = pd.Series("", index=f.index, dtype=object)
        for name, ok in gates:
            nm = name if name else rvol_reason
            nm = pd.Series(nm, index=f.index) if isinstance(nm, (str, np.ndarray)) else nm
            fail = (~ok.fillna(False)) & (reason == "")
            reason = reason.where(~fail, nm)
        sel = trig
        ev = pd.DataFrame({
            "bar_end": f["bar_end"], "symbol": f.get("symbol"), "direction": direction,
            "valid": reason == "", "reason": reason, "breakout_level": level, "entry_type": etype,
        })[sel]
        events.append(ev)
    out = pd.concat(events).sort_values("bar_end")
    return out.reset_index(drop=False).rename(columns={"index": "row"})
