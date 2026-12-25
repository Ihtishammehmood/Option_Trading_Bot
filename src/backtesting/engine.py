"""Backtrader strategy driving the shared strategy/risk/option modules over historical data."""
from __future__ import annotations
import math
from dataclasses import dataclass, field
import backtrader as bt
import numpy as np
import pandas as pd
from src.backtesting.broker import OptionsBroker, Position
from src.backtesting.csv_logger import RunLogger
from src.backtesting.execution import try_fill, _slip
from src.core.config import AppConfig
from src.core.timestamps import parse_hhmm
from src.options.chain import OptionStore
from src.options.contract_metadata import dividend_yield, expiry_time, multiplier
from src.options.contract_selector import select_contract
from src.options.implied_volatility import time_to_expiry_years
from src.risk.risk_engine import (PortfolioRisk, size_position, underlying_invalidation, premium_stop,
                                  premium_targets, underlying_breached)
from src.risk.stop_loss import calculate_exit_plan, confirmed_swing_high, confirmed_swing_low

REGIME_NAME = {1: "BULLISH", 0: "NEUTRAL", -1: "BEARISH"}


@dataclass
class Context:
    cfg: AppConfig
    logger: RunLogger
    traded: list[str]
    stores: dict[str, OptionStore]
    und_close: dict[str, pd.Series]               # 1m underlying close by bar_end
    events: dict[str, dict[pd.Timestamp, list[dict]]]
    instrument_type: dict[str, str]
    summary: dict = field(default_factory=dict)


def _ts(x) -> pd.Timestamp:
    return pd.Timestamp(bt.num2date(x)).round("s")


class OptionsStrategy(bt.Strategy):
    params = (("ctx", None),)

    def __init__(self):
        c: Context = self.p.ctx
        self.c, self.cfg, self.log = c, c.cfg, c.logger
        self.broker_o = OptionsBroker(c.cfg.backtest.initial_capital, c.cfg.execution.commission_per_contract)
        self.risk = PortfolioRisk(c.cfg.risk, c.cfg.backtest.initial_capital)
        self.pending_entries: list[dict] = []
        self.oid = 0; self.sid = 0; self.tid = 0
        self.cur_day = None; self.day_start_eq = c.cfg.backtest.initial_capital
        self.peak_eq = self.day_start_eq; self.day_trades = 0
        self.eq_hist: list[float] = []; self.n_events_logged = 0; self.last_now = None
        self.closed: list[dict] = []
        self.cut = parse_hhmm(c.cfg.risk.session_cutoff_time)

    # ------------------------------------------------------------------ helpers
    def _next_oid(self): self.oid += 1; return f"O{self.oid:06d}"

    def _feeds(self, now):
        out = {}
        for d in self.datas[1:]:
            if _ts(d.datetime[0]) == now:
                out[d._name] = d
        return out

    def _day(self, sym, now):
        return self.c.stores[sym].day(now)

    def _marks(self, now) -> dict[str, float]:
        m = {}
        for p in self.broker_o.positions.values():
            day = self._day(p.symbol, now)
            st = day.last_state(p.contract_id, now) if day else None
            m[p.pos_id] = float(st[self.cfg.execution.mark_basis]) if st else p.entry_price
        return m

    def _flush_risk_events(self):
        while self.risk.events:
            e = self.risk.events.pop(0); self.log.write("risk_events", {**e, "timestamp": e["timestamp"]})

    def _risk_event(self, t, kind, symbol, detail):
        self.log.write("risk_events", {"timestamp": t, "event_type": kind, "symbol": symbol, "detail": detail})

    def _order_row(self, oid, sig, t, sym, cid, side, qty, req, px, comm, slip, status, why, purpose):
        self.log.write("orders", dict(order_id=oid, signal_id=sig, timestamp=t, underlying_symbol=sym, contract_symbol=cid,
                                      side=side, quantity=qty, requested_price=req, execution_price=px, commission=comm,
                                      slippage=slip, execution_status=status, rejection_reason=why, purpose=purpose))

    # ------------------------------------------------------------------ main loop
    def next(self):
        now = _ts(self.datas[0].datetime[0]); self.last_now = now
        feeds = self._feeds(now)
        if now.date() != self.cur_day:
            self._roll_day(now)
        marks = self._marks(now)
        eq = self.broker_o.equity(marks)
        self.risk.on_bar(now, eq); self._flush_risk_events()
        self._process_pending_entries(now, feeds)
        self._process_pending_exits(now, feeds)
        for p in list(self.broker_o.positions.values()):
            if p.symbol in feeds and p.pending_exit is None:
                self._evaluate_exit(p, now, feeds[p.symbol])
        # positions whose underlying has no bar now must still be flattened at the cutoff
        if now.hour * 60 + now.minute >= self.cut:
            for p in self.broker_o.positions.values():
                if p.pending_exit is None and p.symbol not in feeds:
                    p.pending_exit = dict(reason="session_cutoff", qty=p.qty_open, t_dec=now, oid=self._next_oid())
                    self._order_row(p.pending_exit["oid"], p.signal_id, now, p.symbol, p.contract_id, "SELL", p.qty_open, "", "", "",
                                    "", "SUBMITTED", "session_cutoff(no_underlying_bar)", "EXIT")
        for sym, d in feeds.items():
            for ev in self.c.events.get(sym, {}).get(now, []):
                self._handle_event(ev, now, d)
        marks = self._marks(now)
        self._log_equity(now, marks)

    # ------------------------------------------------------------------ entries
    def _handle_event(self, ev: dict, now: pd.Timestamp, d):
        sym = ev["symbol"]; direction = ev["direction"]
        regime = REGIME_NAME.get(int(d.regime_code[0]) if not math.isnan(d.regime_code[0]) else 0, "NEUTRAL")
        spot = float(d.close[0])
        base_rej = dict(timestamp=now, underlying_symbol=sym, direction=direction, underlying_price=spot, market_regime=regime)
        if not ev["valid"]:
            self.log.write("rejected_signals", {**base_rej, "rejection_stage": "entry_rules", "rejection_reason": ev["reason"],
                                                "risk_check_result": "NOT_EVALUATED"})
            return
        day = self._day(sym, now)
        if day is None:
            self.log.write("rejected_signals", {**base_rej, "rejection_stage": "contract_selection",
                                                "rejection_reason": "no_option_data_for_day", "risk_check_result": "NOT_EVALUATED"})
            return
        u = self.c.und_close[sym]
        und_day = u.loc[now.normalize():now.normalize() + pd.Timedelta(days=1)]
        sel = select_contract(day, now, direction, spot, und_day, self.cfg, sym)
        if sel.selected is None:
            cnt = sel.candidates["status"].value_counts().to_dict() if len(sel.candidates) else {}
            why = sel.reason + (f"[{';'.join(f'{k}:{v}' for k, v in cnt.items())}]" if cnt else "")
            self.log.write("rejected_signals", {**base_rej, "rejection_stage": "contract_selection", "rejection_reason": why,
                                                "risk_check_result": "NOT_EVALUATED"})
            return
        best = sel.selected
        for r in sel.candidates[sel.candidates["status"] == "eligible_not_best"].head(5).itertuples():
            self.log.write("rejected_signals", {**base_rej, "rejection_stage": "contract_ranking",
                                                "rejection_reason": f"ranked_lower(score={r.score:.3f})",
                                                "rejected_contract": r.contract_id, "risk_check_result": "NOT_EVALUATED"})
        self.sid += 1; sig = f"S{self.sid:06d}"
        mult = multiplier(self.cfg, sym); ex = self.cfg.execution
        est_price = float(best.last_price) + _slip(float(best.last_price), ex)
        marks = self._marks(now); equity = self.broker_o.equity(marks)
        allowed, why, budget = self.risk.check_entry(now, sym, equity)
        qty, _ = size_position(budget, est_price, mult, ex.commission_per_contract) if allowed else (0, 0)
        status = "APPROVED"
        if not allowed:
            status = "REJECTED_RISK"
        elif qty < 1:
            status, why = "REJECTED_RISK", "position_size_zero(premium exceeds risk budget)"
        cal_dte = (pd.Timestamp(best.expiration).date() - now.date()).days
        lb = self.cfg.stop_loss.swing_lookback
        hist_n = min(len(d), max(60, 2 * lb + 20))
        lows = list(d.low.get(ago=0, size=hist_n)) if hist_n > 0 else []
        highs = list(d.high.get(ago=0, size=hist_n)) if hist_n > 0 else []
        sw_low = confirmed_swing_low(lows, lookback=lb)
        sw_high = confirmed_swing_high(highs, lookback=lb)
        t_yrs = float(time_to_expiry_years(pd.Series([now]), pd.Series([best.expiration]), expiry_time(self.cfg, sym))[0])
        tick = self.cfg.stop_loss.tick_size_overrides.get(sym, self.cfg.stop_loss.default_tick_size)
        plan = calculate_exit_plan(
            direction=direction,
            dte=cal_dte,
            underlying_entry=spot,
            atr=float(d.atr[0]),
            entry_premium=est_price,
            stop_cfg=self.cfg.stop_loss,
            target_multipliers=self.cfg.targets.multipliers,
            swing_low=sw_low,
            swing_high=sw_high,
            strike=float(best.strike),
            t_years=t_yrs,
            r=self.cfg.specs.risk_free_rate,
            q=dividend_yield(self.cfg, sym),
            iv=float(best.iv_est) if pd.notna(best.iv_est) else None,
            entry_bid=None,
            entry_ask=None,
            tick_size=tick,
        )
        row = dict(timestamp=now, signal_id=sig, strategy_version=self.cfg.strategy.version, underlying_symbol=sym,
                   direction=direction, signal_type="CALL" if direction == "BULLISH" else "PUT", timeframe="5min",
                   market_regime=regime, underlying_price=spot, ema_9=d.ema9[0], ema_21=d.ema21[0], ema_50=d.ema50[0],
                   vwap=d.vwap[0], rsi_14=d.rsi[0], adx_14=d.adx[0], atr_14=d.atr[0], rvol=d.rvol[0], pdh=d.pdh[0], pdl=d.pdl[0],
                   opening_range_high=d.or_high[0], opening_range_low=d.or_low[0], selected_contract=best.contract_id,
                   expiration=best.expiration.date(), strike=best.strike, option_type=best.option_type,
                   option_bid="UNAVAILABLE", option_ask="UNAVAILABLE", option_mid="UNAVAILABLE", delta=best.delta_est,
                   gamma=best.gamma_est, theta=best.theta_est, vega=best.vega_est, implied_volatility=best.iv_est,
                   quote_timestamp=best.last_bar_end, signal_status=status, entry_type=ev["entry_type"],
                   breakout_level=ev["breakout_level"], option_last_price=best.last_price,
                   greeks_method="ESTIMATE:BSM-European+bisection-IV (not exchange Greeks)",
                   **plan.as_dict())
        self.log.write("signals", row)
        if status != "APPROVED":
            self.log.write("rejected_signals", {**base_rej, "rejection_stage": "risk_management", "rejection_reason": why,
                                                "rejected_contract": best.contract_id, "risk_check_result": "FAILED"})
            self._risk_event(now, "ENTRY_REJECTED", sym, why)
            return
        risk_reserved = qty * est_price * mult
        pos_id = f"P{self.sid:06d}"
        self.risk.register_open(pos_id, sym, risk_reserved)
        self.pending_entries.append(dict(pos_id=pos_id, sig=sig, sym=sym, cid=best.contract_id, t_dec=now, budget=budget,
                                         qty=qty, est=est_price, mult=mult, ev=ev, best=best, atr=float(d.atr[0]),
                                         regime=regime, direction=direction, oid=self._next_oid()))
        self._order_row(self.pending_entries[-1]["oid"], sig, now, sym, best.contract_id, "BUY", qty, est_price, "", "", "",
                        "SUBMITTED", "", "ENTRY")

    def _process_pending_entries(self, now, feeds):
        keep = []
        ex, rc = self.cfg.execution, self.cfg.risk
        for o in self.pending_entries:
            if o["t_dec"] >= now:
                keep.append(o); continue
            day = self._day(o["sym"], now)
            f = try_fill(day, o["cid"], "BUY", o["t_dec"], now, ex) if day else None
            if f is None or f.status != "FILLED":
                if (now - o["t_dec"]) >= pd.Timedelta(minutes=ex.max_fill_delay_minutes):
                    self.risk.open.pop(o["pos_id"], None)
                    self._order_row(o["oid"], o["sig"], now, o["sym"], o["cid"], "BUY", o["qty"], o["est"], "", "", "",
                                    "NO_FILL", "no_trade_bar_within_fill_window", "ENTRY")
                else:
                    keep.append(o)
                continue
            per = f.price * o["mult"] + 2 * ex.commission_per_contract
            qty = min(o["qty"], int(o["budget"] // per))
            if qty < 1:
                self.risk.open.pop(o["pos_id"], None)
                self._order_row(o["oid"], o["sig"], now, o["sym"], o["cid"], "BUY", o["qty"], o["est"], f.price, "", f.slippage,
                                "REJECTED", "fill_price_exceeds_risk_budget", "ENTRY")
                self._risk_event(now, "FILL_REJECTED_BUDGET", o["sym"], f"fill={f.price}")
                continue
            if qty < o["qty"]:
                self._risk_event(f.ts, "POSITION_SIZE_REDUCED", o["sym"], f"{o['qty']}->{qty} at fill {f.price}")
            b = o["best"]; ev = o["ev"]
            t1, t2 = premium_targets(f.price, rc.maximum_option_loss_percentage, rc.first_target_r, rc.second_target_r)
            R = f.price * rc.maximum_option_loss_percentage
            pos = Position(
                pos_id=o["pos_id"], signal_id=o["sig"], symbol=o["sym"], contract_id=o["cid"], option_type=b.option_type,
                direction=o["direction"], expiration=b.expiration, strike=b.strike, multiplier=o["mult"], qty=qty, qty_open=qty,
                entry_ts=f.ts, entry_price=f.price, entry_basis=f.basis_price,
                stop_underlying=underlying_invalidation(o["direction"], ev["breakout_level"], o["atr"], rc.stop_atr_multiple),
                stop_premium=premium_stop(f.price, rc.maximum_option_loss_percentage), t1=t1, t2=t2,
                max_risk=qty * f.price * o["mult"] + 2 * ex.commission_per_contract * qty,
                initial_risk_at_stop=qty * R * o["mult"], entry_reason=f"{ev['entry_type']} breakout",
                market_regime=o["regime"], entry_type=ev["entry_type"], dte=int(b.dte), delta=float(b.delta_est),
                breakout_level=float(ev["breakout_level"]), extreme_close=float(self._last_close(o["sym"], feeds)))
            c = self.broker_o.buy(pos, f.price, qty)
            pos.entry_slippage_usd = f.slippage * qty * o["mult"]; pos.slippage_usd = pos.entry_slippage_usd
            self.risk.update_risk(pos.pos_id, qty * f.price * o["mult"])
            self._order_row(o["oid"], o["sig"], f.ts, o["sym"], o["cid"], "BUY", qty, o["est"], f.price, c, f.slippage,
                            "FILLED", "", "ENTRY")
        self.pending_entries = keep

    def _last_close(self, sym, feeds):
        d = feeds.get(sym)
        return d.close[0] if d is not None else np.nan

    # ------------------------------------------------------------------ exits
    def _evaluate_exit(self, p: Position, now: pd.Timestamp, d):
        rc = self.cfg.risk
        close, atr = float(d.close[0]), float(d.atr[0])
        mins = now.hour * 60 + now.minute
        bull = p.direction == "BULLISH"
        p.extreme_close = max(p.extreme_close, close) if bull else min(p.extreme_close, close)
        day = self._day(p.symbol, now)
        t0 = max(now - pd.Timedelta(minutes=5), p.entry_ts)
        lo = day.min_low_between(p.contract_id, t0, now) if day else np.nan
        hi = day.max_high_between(p.contract_id, t0, now) if day else np.nan
        regime = int(d.regime_code[0]) if not math.isnan(d.regime_code[0]) else 0
        reason, qty = None, p.qty_open
        if mins >= self.cut: reason = "session_cutoff"
        elif now.normalize() >= p.expiration: reason = "expiration"
        elif (now - p.entry_ts) >= pd.Timedelta(minutes=rc.max_holding_minutes): reason = "max_holding_period"
        elif underlying_breached(p.direction, close, p.stop_underlying): reason = "underlying_invalidation_stop"
        elif not math.isnan(lo) and lo <= p.stop_premium: reason = "premium_stop"
        elif rc.exit_on_regime_flip and regime == (-1 if bull else 1): reason = "setup_invalid_regime_flip"
        elif not math.isnan(hi) and hi >= p.t2: reason = "target_2"
        elif not p.t1_done and not math.isnan(hi) and hi >= p.t1:
            if p.qty_open >= 2:
                reason, qty = "target_1_partial", max(1, int(p.qty_open * rc.first_target_exit_percentage))
            else:
                p.t1_done = True
                self._risk_event(now, "PARTIAL_EXIT_NOT_POSSIBLE", p.symbol, "single contract: trailing stop activated at T1")
        elif p.t1_done:
            trail = p.extreme_close - rc.trail_atr_multiple * atr if bull else p.extreme_close + rc.trail_atr_multiple * atr
            if (close < trail) if bull else (close > trail): reason = "trailing_stop"
        if reason:
            p.pending_exit = dict(reason=reason, qty=qty, t_dec=now, oid=self._next_oid())
            self._order_row(p.pending_exit["oid"], p.signal_id, now, p.symbol, p.contract_id, "SELL", qty, "", "", "", "",
                            "SUBMITTED", reason, "EXIT")

    def _process_pending_exits(self, now, feeds):
        ex = self.cfg.execution
        for p in list(self.broker_o.positions.values()):
            pe = p.pending_exit
            if pe is None or pe["t_dec"] >= now:
                continue
            day = self._day(p.symbol, now)
            f = try_fill(day, p.contract_id, "SELL", pe["t_dec"], now, ex) if day else None
            if (f is None or f.status != "FILLED") and (now.hour * 60 + now.minute) >= parse_hhmm(self.cfg.market.session_close):
                st = day.last_state(p.contract_id, now) if day else None
                px = max((st["close"] if st else p.entry_price) - _slip(st["close"] if st else p.entry_price, ex), 0.01)
                from src.backtesting.execution import Fill
                f = Fill("FILLED", px, px, 0.0, now)
                self._risk_event(now, "FORCED_EXIT_NO_LIQUIDITY", p.symbol, f"{p.contract_id} at last trade-slippage {px:.2f}")
                self.log.write("data_quality", {"timestamp": now, "symbol": p.symbol, "issue": "forced_exit_no_trade_bars", "count": 1})
            if f is None or f.status != "FILLED":
                continue
            qty = min(pe["qty"], p.qty_open)
            r = self.broker_o.sell(p, f.price, qty, f.basis_price, f.slippage, f.ts, pe["reason"])
            self._order_row(pe["oid"], p.signal_id, f.ts, p.symbol, p.contract_id, "SELL", qty, "", f.price, r["commission"],
                            f.slippage, "FILLED", pe["reason"], "EXIT")
            p.pending_exit = None
            if pe["reason"] == "target_1_partial":
                p.t1_done = True
            if p.qty_open <= 0:
                self._finalize(p, now)
            else:
                self.risk.update_risk(p.pos_id, p.qty_open * p.entry_price * p.multiplier)

    def _finalize(self, p: Position, now):
        self.broker_o.close(p.pos_id)
        net = p.gross - p.commission
        self.tid += 1
        hold = p.last_exit_ts - p.entry_ts
        row = dict(trade_id=f"T{self.tid:06d}", signal_id=p.signal_id, underlying_symbol=p.symbol, option_contract=p.contract_id,
                   direction=p.direction, expiration=p.expiration.date(), strike=p.strike, entry_timestamp=p.entry_ts,
                   exit_timestamp=p.last_exit_ts, entry_premium=p.entry_price, exit_premium=round(p.exit_value / p.qty, 4),
                   quantity=p.qty, contract_multiplier=p.multiplier, gross_pnl=round(p.gross, 2), net_pnl=round(net, 2),
                   commission=round(p.commission, 2), slippage=round(p.slippage_usd, 2), maximum_risk=round(p.max_risk, 2),
                   return_percentage=round(100 * net / (p.entry_price * p.qty * p.multiplier), 4),
                   r_multiple=round(net / p.initial_risk_at_stop, 4) if p.initial_risk_at_stop else "", holding_period=str(hold),
                   entry_reason=p.entry_reason, exit_reason=">".join(p.exit_reasons), option_type=p.option_type,
                   instrument_type=self.c.instrument_type.get(p.symbol, ""), dte_at_entry=p.dte, delta_at_entry=round(p.delta, 4),
                   market_regime=p.market_regime, entry_type=p.entry_type)
        self.log.write("trades", row); self.closed.append(row); self.day_trades += 1
        self.risk.register_close(now, p.pos_id, net); self._flush_risk_events()

    # ------------------------------------------------------------------ bookkeeping
    def _roll_day(self, now):
        if self.cur_day is not None:
            self._write_day_metrics()
        self.cur_day = now.date()
        self.day_start_eq = self.broker_o.equity(self._marks(now)); self.day_trades = 0

    def _write_day_metrics(self):
        end_eq = self._last_eq if hasattr(self, "_last_eq") else self.day_start_eq
        self.log.write("portfolio_metrics", dict(date=self.cur_day, start_equity=round(self.day_start_eq, 2), end_equity=round(end_eq, 2),
                                                 daily_return=round(end_eq / self.day_start_eq - 1, 6), trades_closed=self.day_trades,
                                                 open_risk=round(self.risk.total_open_risk(), 2)))

    def _log_equity(self, now, marks):
        eq = self.broker_o.equity(marks); self._last_eq = eq
        self.peak_eq = max(self.peak_eq, eq)
        pv = self.broker_o.position_value(marks)
        unreal = sum((marks.get(p.pos_id, p.entry_price) - p.entry_price) * p.qty_open * p.multiplier for p in self.broker_o.positions.values())
        init = self.cfg.backtest.initial_capital
        self.log.write("equity_curve", dict(timestamp=now, cash=round(self.broker_o.cash, 2), position_value=round(pv, 2),
                                            portfolio_equity=round(eq, 2), realized_pnl=round(self.broker_o.realized, 2),
                                            unrealized_pnl=round(unreal, 2), daily_pnl=round(eq - self.day_start_eq, 2),
                                            cumulative_pnl=round(eq - init, 2), drawdown=round(self.peak_eq - eq, 2),
                                            drawdown_percentage=round(100 * (self.peak_eq - eq) / self.peak_eq, 4),
                                            open_positions=len(self.broker_o.positions)))

    def stop(self):
        now = self.last_now
        if now is None:
            return
        marks = self._marks(now)
        for p in list(self.broker_o.positions.values()):
            st = marks.get(p.pos_id, p.entry_price)
            self.log.write("open_positions", dict(timestamp=now, underlying_symbol=p.symbol, contract_symbol=p.contract_id,
                                                  quantity=p.qty_open, entry_price=p.entry_price, mark_price=st,
                                                  market_value=round(st * p.qty_open * p.multiplier, 2),
                                                  unrealized_pnl=round((st - p.entry_price) * p.qty_open * p.multiplier, 2)))
            self._risk_event(now, "OPEN_AT_END_OF_DATA", p.symbol, "position not closed; excluded from trades.csv, included in equity")
        self._write_day_metrics()
        for o in self.pending_entries:
            self._order_row(o["oid"], o["sig"], now, o["sym"], o["cid"], "BUY", o["qty"], o["est"], "", "", "", "CANCELLED",
                            "end_of_data", "ENTRY")
        self._flush_risk_events()
        self.c.summary.update(final_equity=self.broker_o.equity(marks), closed_trades=len(self.closed))
