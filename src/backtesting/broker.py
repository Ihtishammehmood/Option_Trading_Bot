"""Options-aware ledger (cash, positions, premium debit/credit, multipliers, commissions).

Backtrader orders/broker model stock-style share positions and cannot represent per-contract multipliers,
premium debits or expiring contracts, so option positions are booked here while Backtrader drives time,
data feeds and the strategy lifecycle.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import pandas as pd
from src.backtesting.commission import commission


@dataclass
class Position:
    pos_id: str; signal_id: str; symbol: str; contract_id: str; option_type: str; direction: str
    expiration: pd.Timestamp; strike: float; multiplier: int
    qty: int; qty_open: int
    entry_ts: pd.Timestamp; entry_price: float; entry_basis: float
    stop_underlying: float; stop_premium: float; t1: float; t2: float
    max_risk: float; initial_risk_at_stop: float
    entry_reason: str; market_regime: str; entry_type: str; dte: int; delta: float; breakout_level: float
    entry_commission: float = 0.0; entry_slippage_usd: float = 0.0
    t1_done: bool = False
    extreme_close: float = 0.0
    gross: float = 0.0; commission: float = 0.0; slippage_usd: float = 0.0
    exit_reasons: list = field(default_factory=list)
    last_exit_ts: pd.Timestamp | None = None
    pending_exit: object = None
    exit_value: float = 0.0       # proceeds-weighted for avg exit premium


class OptionsBroker:
    def __init__(self, cash: float, commission_per_contract: float):
        self.cash = cash; self.cpc = commission_per_contract
        self.positions: dict[str, Position] = {}
        self.realized = 0.0

    def buy(self, p: Position, price: float, qty: int) -> float:
        c = commission(qty, self.cpc)
        self.cash -= price * qty * p.multiplier + c
        p.entry_commission = c; p.commission += c
        self.realized -= c
        self.positions[p.pos_id] = p
        return c

    def sell(self, p: Position, price: float, qty: int, basis: float, slip: float, ts, reason: str) -> dict:
        c = commission(qty, self.cpc)
        self.cash += price * qty * p.multiplier - c
        gross = (price - p.entry_price) * qty * p.multiplier
        p.gross += gross; p.commission += c
        p.slippage_usd += slip * qty * p.multiplier
        p.exit_value += price * qty
        p.qty_open -= qty; p.last_exit_ts = ts; p.exit_reasons.append(reason)
        self.realized += gross - c
        return {"gross": gross, "commission": c}

    def position_value(self, marks: dict[str, float]) -> float:
        return sum(marks.get(p.pos_id, p.entry_price) * p.qty_open * p.multiplier for p in self.positions.values())

    def equity(self, marks: dict[str, float]) -> float:
        return self.cash + self.position_value(marks)

    def close(self, pos_id: str) -> Position:
        return self.positions.pop(pos_id)
