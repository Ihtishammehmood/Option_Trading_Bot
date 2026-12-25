"""Live signal runner. Reuses the Phase-1 strategy code unchanged:
build_features -> compute_regime -> evaluate_entries -> (live quote) contract selection -> PortfolioRisk -> size/stops/targets.
ALERTS ONLY: nothing in this module (or the project) can place, modify or cancel a broker order."""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
import numpy as np
import pandas as pd
from src.core.config import AppConfig
from src.data.normalization import dataset_paths, load_underlying_1m
from src.data.reconciliation import calibrate_volume, reconcile_levels, reconcile_spot
from src.live.bar_store import BarStore
from src.live.events import EventCalendar
from src.live.health_monitor import HealthMonitor, SystemState
from src.live.live_risk import LiveRisk
from src.live.scheduler import NY, MarketCalendar
from src.live.signal_manager import SignalManager, make_signal_id
from src.live.state_manager import StateManager
from src.monitoring import audit
from src.monitoring.metrics import Metrics
from src.notifications.delivery_queue import DeliveryWorker
from src.notifications.notification_manager import NotificationManager
from src.options.contract_metadata import multiplier as cfg_multiplier
from src.options.live_selector import select_contract_live
from src.providers.base import EntitlementError, NotSupported, ProviderError, utcnow
from src.risk.risk_engine import premium_stop, premium_targets, size_position, underlying_invalidation
from src.strategy.entry_rules import REQUIRED, evaluate_entries
from src.strategy.equity_analysis import build_features
from src.strategy.market_regime import attach_regime, compute_regime

log = logging.getLogger("app")
slog = logging.getLogger("strategy")


@dataclass
class Providers:
    ibkr: object
    theta: object
    yf: object | None = None


@dataclass
class CycleReport:
    boundary: pd.Timestamp | None = None
    skipped: str | None = None
    stale: list[str] = field(default_factory=list)
    valid_events: int = 0
    signals: list[str] = field(default_factory=list)
    rejections: list[dict] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)


class LiveRunner:
    def __init__(self, cfg: AppConfig, state: StateManager, providers: Providers, notifier: NotificationManager, worker: DeliveryWorker,
                 bars: BarStore | None = None, calendar: MarketCalendar | None = None, clock=utcnow, offline_root: str | None = None):
        self.cfg, self.live = cfg, cfg.live
        self.s, self.p, self.n, self.worker, self.clock = state, providers, notifier, worker, clock
        self.bars = bars or BarStore(cfg.live.bar_cache_dir)
        self.cal = calendar or MarketCalendar(cfg.live.extra_closures, cfg.live.early_closes)
        self.health = HealthMonitor(state, notifier)
        self.risk = LiveRisk(cfg, state)
        self.sigs = SignalManager(cfg, state, notifier, self.cal)
        self.metrics = Metrics()
        self.offline_root = offline_root
        self.symbols = cfg.live.symbols or cfg.symbols
        self.refs = cfg.regime_references
        self.config_hash = hashlib.sha1(json.dumps(cfg.model_dump(), sort_keys=True, default=str).encode()).hexdigest()[:12]
        self._sem = asyncio.Semaphore(4)
        self.events = EventCalendar(cfg.live.events_path)
        self.account: dict | None = None
        self.rate: float | None = None
        self.div_yield: dict[str, float] = {}
        self.next_ex_div: dict[str, pd.Timestamp | None] = {}
        self.volume_scale: dict[str, float] = {}
        self.blocked: dict[str, str] = {}              # symbol -> integrity reason, rebuilt every trading day
        self.provider_closed_date = None
        self._daykey = None
        self.earnings_source_ok: bool | None = None
        self._started = False

    # ------------------------------------------------------------------ startup / shutdown
    async def startup(self) -> dict:
        now = self.clock()
        self.health.transition(SystemState.CONNECTING, "startup", now)
        self.s.set_kv("config_hash", self.config_hash); self.s.set_kv("strategy_version", self.cfg.strategy.version)
        for prov in (self.p.ibkr, self.p.theta):
            try:
                await prov.connect(); self.health.provider_ok(prov.name, now)
            except ProviderError as e:
                log.error("provider %s failed to connect: %s", prov.name, e); self.health.provider_fail(prov.name, str(e), now)
        rec = self.worker.recover()
        await self._daily_refresh(now)
        warm = await self.warm_up()
        self._started = True
        down = [k for k, v in self.health.providers.items() if not v["ok"]]
        if down:
            self.health.transition(SystemState.DEGRADED, f"providers_down={down}", now)
        else:
            self.health.transition(SystemState.READY, "startup_complete", now)
            self.health.transition(SystemState.RUNNING, "first_cycle_pending", now)
        not_ready = [s for s, w in warm.items() if not w["indicators_ready"]]
        self.n.notify_system("startup", "Options signal bot started", f"State: {self.health.state.value}\nStrategy: {self.cfg.strategy.name} v{self.cfg.strategy.version}\n"
                             f"Symbols: {len(self.symbols)}  Providers down: {down or 'none'}\nWarm-up not ready: {not_ready or 'none'}\n"
                             f"Queue recovery: {rec}\nMODE: ALERTS ONLY — no orders are placed.", now, "start", "🟢")
        return {"recovery": rec, "warmup": warm, "state": self.health.state.value}

    async def shutdown(self, reason: str = "requested"):
        now = self.clock()
        self.health.transition(SystemState.SHUTTING_DOWN, reason, now)
        self.n.notify_system("shutdown", "Options signal bot stopping", f"Reason: {reason}\nPending alerts are persisted and will be handled on next start.", now, "stop", "🔴")
        for _ in range(3):
            try:
                await asyncio.wait_for(self.worker.process_once(), timeout=10)
            except Exception:
                break
        for sym in self.bars.frames:
            self.bars.save(sym)
        for prov in (self.p.ibkr, self.p.theta):
            try: await prov.disconnect()
            except Exception: log.exception("disconnect failed for %s", getattr(prov, "name", "?"))
        self.health.transition(SystemState.STOPPED, reason, self.clock())

    # ------------------------------------------------------------------ reference data (calendar, rate, dividends, events, account)
    async def _daily_refresh(self, now: pd.Timestamp):
        """Once per ET trading date: provider calendar, risk-free rate, dividends, earnings, integrity re-check."""
        now_et = now.tz_convert(NY); key = now_et.date()
        if self._daykey == key:
            return
        self._daykey = key; self.provider_closed_date = None
        th = self.p.theta
        for yr in {key.year, (now_et + pd.Timedelta(days=45)).year}:
            try:
                days = await th.get_calendar_year(yr); self.cal.set_provider_days(days)
                if not days: log.warning("provider calendar for %s unavailable/unparseable; using rule-based calendar", yr)
            except (ProviderError, NotSupported) as e:
                log.warning("provider calendar unavailable (%s); using rule-based calendar", e)
        try:
            if await th.get_open_today() is False:
                self.provider_closed_date = key
        except (ProviderError, NotSupported):
            pass
        if self.live.use_provider_rate_and_dividends:
            try: self.rate = await th.get_risk_free_rate()
            except (ProviderError, NotSupported): self.rate = None
        self.earnings_source_ok = None
        if self.live.event_source_ibkr_wsh:
            for sym in self.symbols:
                if self.earnings_source_ok is False:
                    break
                try:
                    self.events.set_earnings(sym, await self.p.ibkr.get_earnings_dates(sym, days_ahead=1)); self.earnings_source_ok = True
                except (ProviderError, NotSupported) as e:
                    self.earnings_source_ok = False; log.warning("earnings source unavailable: %s", e)
        if self.earnings_source_ok is not True:
            for sym in self.symbols: self.events.set_earnings(sym, None)
        if self._started:                                          # new trading day while running: re-verify history integrity
            sessions = self.cal.last_sessions(key, self.live.warmup_sessions)
            keep = {k: v for k, v in self.blocked.items() if v.startswith("volume_source_mismatch")}
            self.blocked = dict(keep); extra: dict[str, list] = {}
            for sym in list(dict.fromkeys(self.symbols + self.refs)):
                extra[sym] = []; self._integrity(sym, sessions, extra[sym])
            await self._level_check(list(dict.fromkeys(self.symbols + self.refs)), sessions, extra)
        self.s.set_kv("earnings_source", {True: "ibkr_wsh", False: "unavailable", None: "disabled"}[self.earnings_source_ok])

    async def _dividends(self, sym: str, spot: float):
        if sym in self.div_yield or not self.live.use_provider_rate_and_dividends:
            return
        try:
            now = self.clock().tz_convert(NY).tz_localize(None)
            d = await self.p.theta.get_dividends(sym, now - pd.Timedelta(days=365), now + pd.Timedelta(days=60))
        except (ProviderError, NotSupported):
            return
        if d.empty:
            self.div_yield[sym] = 0.0; self.next_ex_div[sym] = None; return
        past = d[d["ex_date"] <= now]
        self.div_yield[sym] = float(past["amount"].sum() / spot) if spot else 0.0
        fut = d[d["ex_date"] > now]
        self.next_ex_div[sym] = fut["ex_date"].iloc[0] if len(fut) else None

    async def _refresh_account(self, now: pd.Timestamp):
        if not self.live.use_ibkr_account:
            return
        try:
            self.account = await self.p.ibkr.get_account_snapshot()
        except (ProviderError, NotSupported) as e:
            if self.account is not None: log.warning("IBKR account snapshot failed (%s); falling back to configured equity/manual positions", e)
            self.account = None

    # ------------------------------------------------------------------ warm-up (history comes from ThetaData/IBKR, not offline files)
    async def _fetch_history(self, sym: str, need: list, today, notes: list[str]) -> None:
        auto_order = ["ibkr", "thetadata"] if sym == "SPX" else ["thetadata", "ibkr"]
        order = {"auto": auto_order, "thetadata": ["thetadata"], "ibkr": ["ibkr"]}[self.live.history_source]
        d0, d1 = min(need), max(need)
        now_et = self.clock().tz_convert(NY).tz_localize(None)
        for src in order:
            try:
                if src == "thetadata":
                    df = await self.p.theta.get_history_bars_1m(sym, d0, d1)
                else:
                    cal_days = (pd.Timestamp(today) - pd.Timestamp(d0)).days + 1
                    df = await self.p.ibkr.get_underlying_bars(sym, lookback_minutes=cal_days * 1440)
                if df is None or df.empty:
                    notes.append(f"{src}_returned_no_history"); continue
                self.bars.merge(sym, df, now_et, f"{src}_history"); notes.append(f"history_from_{src}")
                return
            except (ProviderError, NotSupported) as e:
                notes.append(f"{src}_history_failed:{type(e).__name__}")

    async def _ibkr_catchup(self, sym: str, now_et: pd.Timestamp, notes: list[str]) -> None:
        """Recent sessions + today from IBKR (primary live source). Volume units are calibrated against existing history first."""
        if not self.health.providers.get("ibkr", {}).get("ok", False):
            return
        try:
            df = await self.p.ibkr.get_underlying_bars(sym, lookback_minutes=2 * 390)
        except (ProviderError, NotSupported) as e:
            notes.append(f"ibkr_recent_failed:{type(e).__name__}"); return
        scale = 1.0
        if self.live.volume_scale_policy == "auto" and sym in self.bars.frames:
            cal = calibrate_volume(self.bars.frame(sym)[["bar_start", "volume"]], df[["bar_start", "volume"]])
            scale = cal.scale
            if cal.status == "LOT_SCALED": notes.append(f"ibkr_volume_rescaled_x{cal.scale:g}")
            if cal.status == "MISMATCH":
                self.blocked[sym] = f"volume_source_mismatch(ratio={cal.ratio:.2f})"; notes.append(self.blocked[sym])
        self.volume_scale[sym] = scale
        self.bars.merge(sym, df, now_et, "ibkr_recent", volume_scale=scale)

    def _integrity(self, sym: str, sessions: list, notes: list[str]) -> None:
        """History must be trustworthy BEFORE signals: PDH/PDL come from the previous session, RVOL from older ones."""
        if not sessions:
            return
        cov = {d: self.bars.coverage(sym, d, m) for d, m in sessions}
        prev_d, _ = sessions[-1]
        if cov[prev_d] < self.live.min_session_coverage and sym not in self.blocked:
            self.blocked[sym] = f"previous_session_incomplete({prev_d}:{cov[prev_d]:.0%})"; notes.append(self.blocked[sym])
        older_bad = [d for d, _m in sessions[:-1] if 0 < cov[d] < self.live.min_session_coverage]
        if older_bad:
            n = self.bars.drop_sessions(sym, older_bad); notes.append(f"dropped_{len(older_bad)}_incomplete_older_sessions")
            logging.getLogger("data_quality").warning("%s dropped incomplete sessions %s (%d bars)", sym, older_bad, n)

    async def _level_check(self, symbols: list[str], sessions: list, notes: dict) -> None:
        """Independent cross-check of previous-day high/low (yfinance daily, supplementary)."""
        if self.p.yf is None or not sessions:
            return
        prev_d = pd.Timestamp(sessions[-1][0])
        for sym in symbols:
            try:
                dd = await self.p.yf.get_daily_bars(sym, 10)
            except (ProviderError, NotSupported):
                continue
            ref = dd[dd["date"] == prev_d]
            f = self.bars.frame(sym)
            if ref.empty or f.empty:
                continue
            day = f[f["bar_start"].dt.normalize() == prev_d]
            if day.empty:
                continue
            flags = reconcile_levels(float(day["high"].max()), float(day["low"].min()), float(ref["high"].iloc[0]), float(ref["low"].iloc[0]),
                                     self.live.level_mismatch_tolerance)
            if flags:
                notes.setdefault(sym, []).append("level_check:" + ";".join(flags))
                logging.getLogger("data_quality").warning("%s previous-day level mismatch vs yfinance: %s", sym, flags)
                if self.live.block_on_level_mismatch and sym not in self.blocked:
                    self.blocked[sym] = "pdh_pdl_mismatch"

    async def warm_up(self) -> dict:
        """Build/refresh 1m history for every symbol from ThetaData (then IBKR); no offline files are required."""
        now = self.clock(); now_et = now.tz_convert(NY).tz_localize(None); today = now_et.date()
        self.blocked = {}
        sessions = self.cal.last_sessions(today, self.live.warmup_sessions)
        symbols = list(dict.fromkeys(self.symbols + self.refs))
        extra: dict[str, list] = {}
        out = {}
        for sym in symbols:
            notes: list[str] = []
            self.bars.load_cache(sym)
            if self.live.offline_history_root:                        # OPTIONAL extra history, never required
                try:
                    from src.data.normalization import load_underlying_1m
                    off = load_underlying_1m(self.cfg, sym, self.live.offline_history_root, start=now_et - pd.Timedelta(days=self.live.warmup_days))
                    if len(off): self.bars.merge(sym, off, source="offline")
                except Exception as e:
                    notes.append(f"offline_history_unavailable:{type(e).__name__}")
            need = self.bars.missing_sessions(sym, sessions, self.live.min_session_coverage)
            if need:
                await self._fetch_history(sym, need, today, notes)
            await self._ibkr_catchup(sym, now_et, notes)
            self._integrity(sym, sessions, notes)
            extra[sym] = notes
        await self._level_check(symbols, sessions, extra)
        for sym in symbols:
            out[sym] = self._readiness(sym, extra[sym])
            self.bars.save(sym)
        return out

    def _bars_for_features(self, sym: str, boundary: pd.Timestamp | None = None) -> pd.DataFrame:
        f = self.bars.frame(sym, boundary)
        if sym == "SPX" and not f.empty and (f["volume"] <= 0).all():
            spy = self.bars.frame("SPY", boundary)
            if not spy.empty:
                f = f.copy()
                f["volume"] = f["bar_start"].map(spy.set_index("bar_start")["volume"]).fillna(0.0)
        return f

    def _readiness(self, sym: str, notes: list[str]) -> dict:
        f = self._bars_for_features(sym)
        r = {"rows": len(f), "last_bar_end": str(self.bars.last_bar_end(sym)), "notes": notes, "indicators_ready": False,
             "blocked": self.blocked.get(sym)}
        if len(f) > 500:
            feat = build_features(f, self.cfg)
            last = feat.iloc[-1]
            r["indicators_ready"] = bool(last[REQUIRED].notna().all() and pd.notna(last["rvol"]))
            r["sessions"] = int(feat["bar_start"].dt.normalize().nunique())
        return r

    # ------------------------------------------------------------------ one decision cycle
    async def _refresh(self, now: pd.Timestamp, now_et: pd.Timestamp, symbols: list[str]) -> dict[str, str]:
        errs: dict[str, str] = {}
        async def one(sym):
            async with self._sem:
                try:
                    df = await self.p.ibkr.get_underlying_bars(sym, lookback_minutes=30)
                    self.health.provider_ok("ibkr", now)
                    rep = self.bars.merge(sym, df, now_et, "ibkr", volume_scale=self.volume_scale.get(sym, 1.0))
                    if rep.flags or rep.invalid:
                        slog.warning("data_quality %s %s", sym, rep)
                except (ProviderError, Exception) as e:                          # noqa: BLE001 - provider failures must not kill the cycle
                    errs[sym] = f"{type(e).__name__}:{e}"
        await asyncio.gather(*(one(s) for s in symbols))
        return errs

    async def _chain(self, sym: str, cache: dict) -> pd.DataFrame | None:
        if sym not in cache:
            try:
                cache[sym] = await self.p.theta.get_option_chain(sym)
                self.health.provider_ok("thetadata", self.clock())
            except EntitlementError as e:
                self.health.provider_fail("thetadata", f"entitlement: {e}", self.clock()); cache[sym] = None
            except ProviderError as e:
                self.health.provider_fail("thetadata", str(e), self.clock()); cache[sym] = None
        return cache[sym]

    def _reject(self, rep: CycleReport, sym, direction, stage, reason, now, **extra):
        d = dict(symbol=sym, direction=direction, stage=stage, reason=reason, **extra)
        rep.rejections.append(d); self.metrics.inc(f"rejected.{stage}")
        audit.decision(self.s, now, "OPPORTUNITY_REJECTED", **d)
        if self.live.notify_rejected_signals:
            self.n.notify_system("rejected_opportunity", f"Rejected: {sym} {direction}", f"{stage}: {reason}", now, f"{sym}:{direction}:{stage}", "🚫")

    async def run_cycle(self, now: pd.Timestamp | None = None) -> CycleReport:
        now = now or self.clock()
        rep = CycleReport()
        now_et = now.tz_convert(NY).tz_localize(None)
        try:
            await self._daily_refresh(now)
        except Exception:
            log.exception("daily refresh failed (continuing with last known reference data)")
        boundary = self.cal.previous_boundary(now)
        rep.boundary = boundary
        if self.provider_closed_date == now.tz_convert(NY).date():
            rep.skipped = "provider_calendar_closed"; return rep
        if boundary is None:
            rep.skipped = "market_closed_or_before_first_bar"
            await self._monitor(now, now_et, rep, {}, {})              # closed-market invalidation of leftover signals
            return rep
        symbols = list(dict.fromkeys(self.symbols + self.refs))
        errs = await self._refresh(now, now_et, symbols)
        await self._refresh_account(now)
        for sym, e in errs.items():
            self.health.provider_fail("ibkr", f"{sym}: {e}", now)
        stale = [s for s in symbols if (self.bars.last_bar_end(s) is None or self.bars.last_bar_end(s) < boundary)]
        rep.stale = stale
        blocking = bool(set(stale) & set(self.refs)) or (bool(stale) and self.live.data_stale_action == "halt_signals")
        if stale:
            self.health.data_stale(",".join(stale[:5]), f"No complete 1m bar through {boundary} for: {stale}", now, blocking)
            self.metrics.inc("stale_cycles")
        else:
            self.health.data_fresh_cycle(now)
        feats, regime = {}, None
        open_sigs = {s["symbol"] for s in self.s.active_signals()}
        in_window = self._in_window(boundary) and self.cal.is_open(now - pd.Timedelta(seconds=1))
        can_gen = self.health.can_signal and in_window and not blocking
        if not can_gen:
            rep.skipped = ("state=" + self.health.state.value) if not self.health.can_signal else ("outside_trading_window" if not in_window else "stale_data_halt")
        chain_cache: dict = {}
        need_feats = set(self.refs) | (set(self.symbols) if can_gen else set()) | open_sigs
        for s in need_feats:
            if s in stale and s not in self.refs: continue
            f = self._bars_for_features(s, boundary)
            if len(f): feats[s] = build_features(f, self.cfg)
        if all(r in feats for r in self.refs):
            regime = compute_regime(feats[self.refs[0]], feats[self.refs[1]])
        if can_gen and regime is not None:
            for sym in self.symbols:
                if sym not in feats or sym in stale:
                    continue
                key = f"last_bar:{sym}"
                if self.s.get_kv(key) == str(boundary):
                    continue
                gaps = self.bars.missing_minutes(sym, boundary.normalize() + pd.Timedelta(hours=9, minutes=30), boundary)
                if gaps > 0:
                    self.health.data_stale(sym, f"{gaps} missing 1m bars today", now, False)
                    self._reject(rep, sym, "-", "data_quality", f"missing_{gaps}_minute_bars_today", now); continue
                f = attach_regime(feats[sym], regime); f["symbol"] = sym
                ev = evaluate_entries(f, self.cfg)
                ev = ev[ev["bar_end"] == boundary]
                for e in ev.itertuples():
                    if not e.valid:
                        slog.info("entry_rejected %s %s %s", sym, e.direction, e.reason); self.metrics.inc("events.rejected_rules")
                        continue                                           # rules-level rejections are logged, not alerted
                    rep.valid_events += 1
                    sid = await self._process_event(sym, e, f.iloc[-1], boundary, now, now_et, rep, chain_cache, feat_df=f)
                    if sid: rep.signals.append(sid)
                self.s.set_kv(key, str(boundary))
        await self._monitor(now, now_et, rep, feats, regime, chain_cache)
        self.s.set_kv("last_cycle_utc", now.isoformat()); self.s.set_kv("last_boundary", str(boundary))
        self.s.set_kv("metrics", json.dumps(self.metrics.snapshot()))
        return rep

    def _ex_div_text(self, sym: str, expiration) -> str:
        if sym not in self.next_ex_div:
            return "UNAVAILABLE"
        d = self.next_ex_div[sym]
        return "NO" if d is None or pd.Timestamp(d) > pd.Timestamp(expiration) else f"YES ({pd.Timestamp(d).date()})"

    def _in_window(self, boundary: pd.Timestamp) -> bool:
        t = boundary.strftime("%H:%M")
        return self.live.trading_window_start <= t <= self.live.trading_window_end

    async def _process_event(self, sym, e, row, boundary, now, now_et, rep, chain_cache, feat_df=None) -> str | None:
        direction = e.direction
        if sym in self.blocked:
            self._reject(rep, sym, direction, "data_integrity", self.blocked[sym], now); return None
        ev_block = self.events.blocking(sym, now)
        if ev_block:
            self._reject(rep, sym, direction, "event_blackout", ev_block, now); return None
        if self.live.require_event_source and not self.events.earnings_known(sym):
            self._reject(rep, sym, direction, "event_blackout", "earnings_source_unavailable", now); return None
        chain = await self._chain(sym, chain_cache)
        if chain is None or chain.empty:
            self._reject(rep, sym, direction, "option_data", "option_chain_unavailable", now); return None
        cs = chain["underlying_price"].dropna()
        recon = reconcile_spot(float(row["close"]), float(cs.median()) if len(cs) else None, self.live.reconcile_tolerance_bps)
        if not recon.safe:
            self._reject(rep, sym, direction, "reconciliation", f"{recon.status}:{';'.join(recon.flags)}", now); return None
        good = chain[chain["data_quality_status"] == "OK"] if "data_quality_status" in chain else chain
        await self._dividends(sym, float(row["close"]))
        sel = select_contract_live(good, now_et, direction, float(row["close"]), self.cfg, sym, rate=self.rate, div_yield=self.div_yield.get(sym))
        if sel.selected is None:
            cnt = sel.candidates["status"].value_counts().to_dict() if len(sel.candidates) else {}
            self._reject(rep, sym, direction, "contract_selection", sel.reason + str(cnt), now); return None
        b = sel.selected
        dec, events = self.risk.check(sym, now, self.account)
        if events:
            self.risk.persist_lockouts(events, now)
            for ev in events:
                self.n.notify_system("risk_lockout", f"Risk lockout: {ev['event_type']}", ev["detail"], now, ev["event_type"], "🛑")
        if not dec.allowed:
            self._reject(rep, sym, direction, "risk_management", dec.reason, now, exposure_basis=dec.exposure_basis); return None
        mult, msrc = None, "IBKR contract details"
        try:
            mult = await self.p.ibkr.get_option_multiplier(sym, {"expiration": b.expiration, "strike": b.strike, "option_type": b.option_type})
        except ProviderError:
            pass
        if not mult:
            mult, msrc = cfg_multiplier(self.cfg, sym), "CONFIG (not verified with broker)"
        ask, bid = float(b.ask), float(b.bid)
        qty, cost = size_position(dec.budget, ask, mult, self.cfg.execution.commission_per_contract)
        if qty < 1:
            self._reject(rep, sym, direction, "risk_management", f"position_size_zero(ask={ask:.2f} x {mult} > budget {dec.budget:.2f})", now); return None
        reason = self.sigs.check_duplicate(sym, direction, b.contract_id, now)
        if reason:
            self._reject(rep, sym, direction, "deduplication", reason, now); return None
        rc = self.cfg.risk
        atr = float(row["atr"]); lvl = float(e.breakout_level)
        from src.options.contract_metadata import dividend_yield as cfg_div_yield, expiry_time as cfg_expiry_time
        from src.options.implied_volatility import time_to_expiry_years
        from src.risk.stop_loss import calculate_exit_plan, confirmed_swing_high, confirmed_swing_low
        cal_dte = (pd.Timestamp(b.expiration).date() - now_et.date()).days
        lb = self.cfg.stop_loss.swing_lookback
        sw_low = confirmed_swing_low(feat_df["low"].tail(max(60, 2 * lb + 20)).tolist(), lookback=lb) if feat_df is not None and len(feat_df) else None
        sw_high = confirmed_swing_high(feat_df["high"].tail(max(60, 2 * lb + 20)).tolist(), lookback=lb) if feat_df is not None and len(feat_df) else None
        t_yrs = float(time_to_expiry_years(pd.Series([now_et]), pd.Series([b.expiration]), cfg_expiry_time(self.cfg, sym))[0])
        rate_used = self.rate if self.rate is not None else self.cfg.specs.risk_free_rate
        div_used = self.div_yield.get(sym, cfg_div_yield(self.cfg, sym))
        tick = self.cfg.stop_loss.tick_size_overrides.get(sym, self.cfg.stop_loss.default_tick_size)
        plan = calculate_exit_plan(
            direction=direction,
            dte=cal_dte,
            underlying_entry=float(row["close"]),
            atr=atr,
            entry_premium=ask,
            stop_cfg=self.cfg.stop_loss,
            target_multipliers=self.cfg.targets.multipliers,
            swing_low=sw_low,
            swing_high=sw_high,
            strike=float(b.strike),
            t_years=t_yrs,
            r=rate_used,
            q=div_used,
            iv=float(b.iv_est) if pd.notna(b.iv_est) else None,
            entry_bid=bid,
            entry_ask=ask,
            tick_size=tick,
        )
        t1, t2 = plan.tp1, plan.tp2
        und_stop = plan.underlying_stop_loss if plan.underlying_stop_loss is not None else underlying_invalidation(direction, lvl, atr, rc.stop_atr_multiple)
        valid_until = self.sigs.valid_until(now)
        sid = make_signal_id(self.cfg.strategy.version, sym, direction, b.contract_id, boundary)
        et_str = lambda t: pd.Timestamp(t).tz_convert(NY).strftime("%Y-%m-%d %H:%M:%S ET")
        payload = dict(
            signal_id=sid, symbol=sym, direction=direction, signal_type="CALL" if direction == "BULLISH" else "PUT",
            strategy_version=self.cfg.strategy.version, config_hash=self.config_hash, contract_id=b.contract_id,
            expiration=str(pd.Timestamp(b.expiration).date()), strike=float(b.strike), delta=float(b.delta_est), gamma=_f(b.gamma_est),
            theta=_f(b.theta_est), vega=_f(b.vega_est), iv=float(b.iv_est), greeks_source=b.greeks_source, option_bid=bid, option_ask=ask,
            spread_pct=float(b.spread_pct), open_interest=_f(b.open_interest), volume=_f(b.volume), quote_timestamp=str(b.quote_timestamp),
            underlying_price=float(row["close"]), ema9=_f(row["ema9_15m"]), ema21=_f(row["ema21_15m"]), ema50=_f(row["ema50_15m"]), vwap=_f(row["vwap"]),
            rsi=_f(row["rsi"]), adx=_f(row["adx"]), atr=atr, rvol=_f(row["rvol"]), regime=row["regime"], breakout_level=lvl, entry_type=e.entry_type,
            underlying_invalidation=und_stop,
            option_stop=plan.premium_stop_loss, t1=t1, t2=t2,
            **plan.as_dict(),
            account_equity=dec.equity,
            risk_budget=dec.budget, quantity=qty, max_premium=qty * ask * mult, est_costs=qty * cost, multiplier=mult, multiplier_source=msrc,
            exposure_basis=dec.exposure_basis, signal_ts=et_str(now), expires_at=et_str(valid_until),
            ex_dividend=self._ex_div_text(sym, b.expiration), rate_used=self.rate if self.rate is not None else self.cfg.specs.risk_free_rate,
            validations=dict(regime="PASSED", trend="PASSED", momentum="PASSED", breakout="PASSED", liquidity="PASSED", risk="PASSED", quotes="PASSED",
                             events="PASSED (earnings clear)" if self.events.earnings_known(sym) else "PASSED (manual blackouts only; no earnings source)"))
        ids = self.sigs.persist_and_notify(payload, now, valid_until)
        audit.decision(self.s, now, "SIGNAL_APPROVED", signal_id=sid, symbol=sym, contract=b.contract_id, qty=qty, exposure_basis=dec.exposure_basis,
                       confirmed_open_risk=dec.confirmed_open_risk, estimated_open_risk=dec.estimated_open_risk, multiplier_source=msrc)
        self.metrics.inc("signals_generated")
        return sid

    async def _monitor(self, now, now_et, rep, feats, regime, chain_cache=None):
        chain_cache = chain_cache if chain_cache is not None else {}
        views = {}
        for sg in self.s.active_signals():
            sym = sg["symbol"]
            if sym in views: continue
            v = {"spot": None, "regime": None, "chain": None}
            f = self.bars.frame(sym)
            if len(f): v["spot"] = float(f["close"].iloc[-1])
            if regime is not None and sym in feats and len(feats[sym]):
                be = feats[sym]["bar_end"].iloc[-1]
                if be in regime.index: v["regime"] = regime.loc[be]
            if self.cal.is_open(now):
                v["chain"] = await self._chain(sym, chain_cache)
            views[sym] = v
        rep.changes = self.sigs.monitor(now, views)

    # ------------------------------------------------------------------ long-running loop
    async def run_forever(self, stop: asyncio.Event):
        wtask = asyncio.create_task(self.worker.run(stop))
        try:
            while not stop.is_set():
                now = self.clock()
                nxt = self.cal.next_boundary(now) + pd.Timedelta(seconds=self.live.bar_close_delay_seconds)
                wait = max((nxt - now).total_seconds(), 0)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=min(wait, 3600))
                    break
                except asyncio.TimeoutError:
                    if wait > 3600: continue
                try:
                    await self._ensure_connected()
                    rep = await self.run_cycle()
                    slog.info("cycle %s skipped=%s stale=%s valid=%s signals=%s rejected=%s changes=%s", rep.boundary, rep.skipped, len(rep.stale),
                              rep.valid_events, rep.signals, len(rep.rejections), rep.changes)
                except Exception:                                                  # a bad cycle must never kill the process
                    log.exception("cycle failed"); self.health.provider_fail("runner", "cycle_exception (see app.log)", self.clock())
        finally:
            stop.set(); await wtask

    async def _ensure_connected(self):
        for prov in (self.p.ibkr, self.p.theta):
            if not await prov.healthy():
                try:
                    await prov.connect(); self.health.provider_ok(prov.name, self.clock()); log.info("reconnected %s", prov.name)
                except ProviderError as e:
                    self.health.provider_fail(prov.name, f"reconnect_failed:{e}", self.clock())


def _f(x):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else float(x)
