"""Live risk: reuses PortfolioRisk. Exposure comes from CONFIRMED positions the user reported (CLI report-position) and,
optionally, ESTIMATED exposure from active alerts. The two are never mixed up in the output."""
from __future__ import annotations
from dataclasses import dataclass
import pandas as pd
from src.core.config import AppConfig
from src.live.scheduler import NY
from src.live.state_manager import StateManager
from src.risk.portfolio_risk import PortfolioRisk


@dataclass
class LiveRiskDecision:
    allowed: bool
    reason: str
    budget: float
    equity: float
    exposure_basis: str          # CONFIRMED_ONLY | CONFIRMED+ESTIMATED_FROM_ALERTS
    estimated_open_risk: float
    confirmed_open_risk: float


class LiveRisk:
    def __init__(self, cfg: AppConfig, state: StateManager):
        self.cfg, self.s = cfg, state

    def _build(self, now: pd.Timestamp, account: dict | None = None) -> tuple[PortfolioRisk, float, float, float, str]:
        rc, lc = self.cfg.risk, self.cfg.live
        closed = sorted([p for p in self.s.manual_positions("CLOSED")], key=lambda p: p["closed_at"])
        et = now.tz_convert(NY)
        day0 = et.normalize().tz_convert("UTC"); wk0 = (et.normalize() - pd.Timedelta(days=et.weekday())).tz_convert("UTC")
        base = lc.account_equity
        pnl_to = lambda t: sum(p["pnl"] for p in closed if pd.Timestamp(p["closed_at"]) < t)
        use_ib = bool(account and account.get("net_liquidation") and lc.use_ibkr_account)
        pr = PortfolioRisk(rc, base)
        if use_ib:
            equity = float(account["net_liquidation"])               # real account equity (includes unrealised P&L)
            self.s.record_equity(now, equity)
            pr.day_start = self.s.first_equity_since(day0) or equity
            pr.week_start = self.s.first_equity_since(wk0) or equity
            pr.peak = max(self.s.peak_equity() or equity, equity)
        else:
            equity = base + pnl_to(now + pd.Timedelta(seconds=1))
            eq = base; peak = base
            for p in closed:
                eq += p["pnl"]; peak = max(peak, eq)
            pr.peak = peak
            pr.day_start, pr.week_start = base + pnl_to(day0), base + pnl_to(wk0)
        pr.day, pr.week = et.date(), tuple(et.isocalendar())[:2]
        streak = 0
        for p in reversed(closed):
            if p["pnl"] < 0: streak += 1
            else: break
        if streak >= rc.consecutive_loss_limit and closed:
            pr.cooldown_until = pd.Timestamp(closed[-1]["closed_at"]) + pd.Timedelta(minutes=rc.cooldown_minutes)
        conf = 0.0
        seen = set()
        if use_ib:
            for p in account["positions"]:
                if p["qty"] > 0 and p["avg_price"]:                     # long options only; shorts are not this bot's exposure model
                    r = p["avg_price"] * p["qty"] * p["multiplier"]; conf += r; seen.add(p["contract_id"])
                    pr.register_open(f"ib:{p['contract_id']}", p["symbol"], r)
        for p in self.s.manual_positions("OPEN"):
            if p["contract_id"] in seen:
                continue
            r = p["entry_price"] * p["qty"] * p["multiplier"]; conf += r
            pr.register_open(f"pos{p['id']}", p["symbol"], r)
        est = 0.0
        if lc.count_signals_as_estimated_exposure:
            confirmed_sigs = {p["signal_id"] for p in self.s.manual_positions("OPEN") if p["signal_id"]}
            for sg in self.s.active_signals():
                if sg["status"] in ("QUEUED", "SENDING", "DELIVERED", "GENERATED") and sg["signal_id"] not in confirmed_sigs:
                    r = sg["payload"].get("max_premium") or 0.0; est += r
                    pr.register_open(f"sig:{sg['signal_id']}", sg["symbol"], r)
        pr.on_bar(now.tz_convert(NY).tz_localize(None), equity)
        for lk in self.s.active_lockouts(now):                     # persisted lockouts survive restarts
            if lk["kind"] == "DAILY_LOSS_LOCKOUT": pr.day_locked = True
            if lk["kind"] == "WEEKLY_LOSS_LOCKOUT": pr.week_locked = True
            if lk["kind"] == "MAX_DRAWDOWN_HALT": pr.halted = True
        return pr, equity, conf, est, "IBKR" if use_ib else "MANUAL"

    def check(self, symbol: str, now: pd.Timestamp, account: dict | None = None) -> tuple[LiveRiskDecision, list[dict]]:
        pr, equity, conf, est, src = self._build(now, account)
        events = list(pr.events)
        et = now.tz_convert(NY).tz_localize(None)
        ok, why, budget = pr.check_entry(et, symbol, equity)
        base_name = "CONFIRMED_IBKR" if src == "IBKR" else "CONFIRMED"
        basis = f"{base_name}+ESTIMATED_FROM_ALERTS" if self.cfg.live.count_signals_as_estimated_exposure else f"{base_name}_ONLY"
        return LiveRiskDecision(ok, why, budget, equity, basis, est, conf), events

    def persist_lockouts(self, events: list[dict], now: pd.Timestamp):
        et = now.tz_convert(NY)
        for e in events:
            if e["event_type"] in ("DAILY_LOSS_LOCKOUT", "WEEKLY_LOSS_LOCKOUT", "MAX_DRAWDOWN_HALT"):
                if e["event_type"] == "DAILY_LOSS_LOCKOUT":
                    until = (et.normalize() + pd.Timedelta(days=1)).tz_convert("UTC")
                elif e["event_type"] == "WEEKLY_LOSS_LOCKOUT":
                    until = (et.normalize() + pd.Timedelta(days=7 - et.weekday())).tz_convert("UTC")
                else:
                    until = now + pd.Timedelta(days=3650)
                if not any(l["kind"] == e["event_type"] for l in self.s.active_lockouts(now)):
                    self.s.add_lockout(e["event_type"], until, e["detail"], now)
