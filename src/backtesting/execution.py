"""Bar-based fill model. NOT a quote replay: no bid/ask exists in the dataset.

Buy  = basis price of the FIRST trade bar starting at/after the decision time, plus slippage.
Sell = basis price of the first such bar minus slippage. No trade bar in the allowed window => no fill.
"""
from __future__ import annotations
from dataclasses import dataclass
import pandas as pd
from src.core.config import ExecutionConfig
from src.options.chain import OptionDay


@dataclass
class Fill:
    status: str                  # FILLED | NO_FILL
    price: float = 0.0           # executed price incl. slippage
    basis_price: float = 0.0     # price before slippage
    slippage: float = 0.0        # per-share slippage applied
    ts: pd.Timestamp | None = None


def _slip(price: float, ex: ExecutionConfig) -> float:
    return max(price * ex.slippage_pct, ex.min_slippage_abs)


def try_fill(day: OptionDay, cid: str, side: str, t_decision: pd.Timestamp, t_now: pd.Timestamp, ex: ExecutionConfig) -> Fill:
    """Look at completed bars in [t_decision, t_now]; fill on the first one with volume (causal)."""
    bars = day.bars_between(cid, t_decision, t_now)
    bars = bars[bars["volume"] > 0] if len(bars) else bars
    if bars.empty:
        return Fill("NO_FILL")
    b = bars.iloc[0]
    if side == "BUY":
        basis = float(b[ex.entry_basis]); s = _slip(basis, ex); price = basis + s
    else:
        basis = float(b[ex.exit_basis]); s = _slip(basis, ex); price = max(basis - s, 0.01)
    return Fill("FILLED", round(price, 4), basis, s, pd.Timestamp(b["bar_end"]))
