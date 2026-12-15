from __future__ import annotations
from dataclasses import dataclass, field
import pandas as pd
from src.core.config import RiskConfig


@dataclass
class OpenRisk:
    symbol: str
    risk: float          # premium (cost basis) still at risk, $


class PortfolioRisk:
    """Tracks lockouts/exposure. Lockouts block NEW entries only; open positions keep following their exit rules."""

    def __init__(self, cfg: RiskConfig, initial_equity: float):
        self.c = cfg
        self.open: dict[str, OpenRisk] = {}
        self.peak = initial_equity
        self.day = None; self.week = None
        self.day_start = self.week_start = initial_equity
        self.day_locked = self.week_locked = self.halted = False
        self.loss_streak = 0
        self.cooldown_until: pd.Timestamp | None = None
        self.group_of = {s: g for g, syms in cfg.correlation_groups.items() for s in syms}
        self.events: list[dict] = []

    def _event(self, t, kind, detail, symbol=""):
        self.events.append({"timestamp": t, "event_type": kind, "symbol": symbol, "detail": detail})

    def on_bar(self, t: pd.Timestamp, equity: float):
        d, w = t.date(), tuple(t.isocalendar())[:2]
        if d != self.day:
            self.day, self.day_start, self.day_locked = d, equity, False
        if w != self.week:
            self.week, self.week_start, self.week_locked = w, equity, False
        self.peak = max(self.peak, equity)
        if not self.day_locked and equity / self.day_start - 1 <= -self.c.maximum_daily_loss:
            self.day_locked = True; self._event(t, "DAILY_LOSS_LOCKOUT", f"equity={equity:.2f} day_start={self.day_start:.2f}")
        if not self.week_locked and equity / self.week_start - 1 <= -self.c.maximum_weekly_loss:
            self.week_locked = True; self._event(t, "WEEKLY_LOSS_LOCKOUT", f"equity={equity:.2f} week_start={self.week_start:.2f}")
        if not self.halted and equity / self.peak - 1 <= -self.c.max_drawdown_threshold:
            self.halted = True; self._event(t, "MAX_DRAWDOWN_HALT", f"equity={equity:.2f} peak={self.peak:.2f}")

    def total_open_risk(self) -> float:
        return sum(p.risk for p in self.open.values())

    def check_entry(self, t: pd.Timestamp, symbol: str, equity: float) -> tuple[bool, str, float]:
        """Returns (allowed, reason, risk_budget_dollars). Budget already capped by open-risk and group limits."""
        c = self.c
        if self.halted: return False, "max_drawdown_halt", 0.0
        if self.day_locked: return False, "daily_loss_lockout", 0.0
        if self.week_locked: return False, "weekly_loss_lockout", 0.0
        if self.cooldown_until is not None and t < self.cooldown_until: return False, "consecutive_loss_cooldown", 0.0
        if len(self.open) >= c.maximum_positions: return False, "max_simultaneous_positions", 0.0
        if sum(1 for p in self.open.values() if p.symbol == symbol) >= c.maximum_positions_per_underlying:
            return False, "max_positions_per_underlying", 0.0
        budget = equity * c.risk_per_trade
        g = self.group_of.get(symbol)
        if g:
            members = [p for p in self.open.values() if self.group_of.get(p.symbol) == g]
            if len(members) >= c.max_positions_per_group: return False, f"correlated_group_limit:{g}", 0.0
            budget = min(budget, equity * c.max_open_risk_per_group - sum(p.risk for p in members))
        budget = min(budget, equity * c.maximum_open_risk - self.total_open_risk())
        if budget <= 0: return False, "open_risk_limit", 0.0
        return True, "", budget

    def register_open(self, pos_id: str, symbol: str, risk: float):
        self.open[pos_id] = OpenRisk(symbol, risk)

    def update_risk(self, pos_id: str, risk: float):
        if pos_id in self.open: self.open[pos_id].risk = risk

    def register_close(self, t: pd.Timestamp, pos_id: str, net_pnl: float):
        self.open.pop(pos_id, None)
        self.loss_streak = self.loss_streak + 1 if net_pnl < 0 else 0
        if self.loss_streak >= self.c.consecutive_loss_limit:
            self.cooldown_until = t + pd.Timedelta(minutes=self.c.cooldown_minutes)
            self._event(t, "CONSECUTIVE_LOSS_COOLDOWN", f"streak={self.loss_streak} until={self.cooldown_until}")
            self.loss_streak = 0
