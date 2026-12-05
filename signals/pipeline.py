"""One cycle of the bot, every minute during the session:

1. market regime (SPY, QQQ, VIX)
2. per symbol: context, the 36 filters, engine consolidation (E1 to E4), direction gate (8 axes)
3. technical trial alerts for milestone 1 (test channel)
4. per candidate with a direction: option chain, contract selection with the contract gates, E5 flow (chain metrics
   and trade side), IV Rank, risk plan, candidate gates, 100-point score, decision
5. CONFIRMED -> fresh quote check -> image card + caption (+ details reply when [telegram] send_details) (SENT);
   WATCH -> watch alert
6. open signals: trigger, targets, invalidation, time stop, expiry, follow-ups
Everything, including rejections with their reasons, is stored in SQLite."""

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta

from alerts.card import CardRenderer
from alerts.formatter import Formatter, fmt_price
from alerts.risk_cards import RiskCards
from alerts.telegram_out import TelegramOut
from analysis import patterns
from analysis.context import BundleCache, SymbolContext
from analysis.direction import DirectionGate
from analysis.engines import EngineConsolidator
from analysis.filters import FilterSet
from analysis.indicators import atr, last
from analysis.regime import RegimeClassifier
from analysis.routing import BUCKETS, BiasRouter, bucket_for_dte, build_route_audit, route_contract
from core.events import EventCalendar
from core.market_calendar import CLOCK
from options.chain import ChainFetcher, age_s, exp_date, mid, spread_pct
from options.ctg import evaluate_ctg
from options.flow import FlowEngine, FlowResult
from options.gates import GateResult, HardGates
from options.iv_rank import IVRank
from options.menu import ContractMenu
from options.selection import Selector, describe
from signals.recorder import Recorder
from signals.risk import RiskPlanner
from signals.score_v2 import ScoreV2
from signals.sell_puts import SellPuts
from signals.circuit_breakers import V27CircuitBreakers
from signals.strategy_guard import StrategyGuard
from signals.scoring import Scorer
from signals.state import SignalManager
from settings import ConfigError

logger = logging.getLogger("pipeline")


class Pipeline:
    def __init__(self, bot):
        cfg = bot.cfg
        self.cfg = cfg
        self.bot = bot
        self.universe = bot.universe
        self.calendar = bot.calendar
        self.store = bot.store
        self.ib = bot.ib
        self.bars = bot.bars
        self.theta = bot.theta
        self.filters = FilterSet(cfg)
        self.engines = EngineConsolidator(cfg)
        self.regime = RegimeClassifier(cfg)
        self.gate = DirectionGate(cfg)
        self.v27_router = BiasRouter.from_config(cfg)
        self.v27_routing_enabled = cfg.bool("v27_routing", "enabled")
        self.v27_e4_min_score = cfg.float("v27_routing", "e4_min_score")
        self.v27_hold_days = {}
        for item in cfg.list("trade_types", "hold_days"):
            name, value = item.split(":")
            self.v27_hold_days[name.strip()] = float(value)
        self.v27_ctg = {
            "adverse_iv_shock": cfg.float("v27_contracts", "adverse_iv_shock"),
            "commission_round_trip": cfg.float("v27_contracts", "commission_round_trip"),
            "dividend_yield": cfg.float("v27_contracts", "dividend_yield"),
            "min_reward_risk": cfg.float("v27_contracts", "ctg_min_reward_risk"),
            "max_emh_fraction": cfg.float("v27_contracts", "ctg_max_emh_fraction"),
        }
        self.mstr_risk_rating = cfg.float("v27_contracts", "mstr_risk_rating")
        self.events = EventCalendar(cfg, self.calendar)
        self.chain = ChainFetcher(cfg, self.theta)
        self.hard = HardGates(cfg, self.store, self.events)
        self.selector = Selector(cfg, self.hard)
        self.ivr = IVRank(cfg, self.theta, self.store, self.calendar, self.universe)
        self.flow = FlowEngine(cfg, self.theta, self.store, self.calendar, self.universe,
                               cfg.int("chain", "strike_range"), self.selector.max_dte())
        self.scorer = Scorer(cfg, self.selector)
        self.risk = RiskPlanner(cfg, self.store, self.universe)
        self.fmt = Formatter(cfg)
        self.card = CardRenderer(cfg, self.fmt.labels)
        self.tg = TelegramOut(cfg, self.store)
        self.signals = SignalManager(cfg, self.store, self.bars, self.ib, self.chain, self.tg, self.fmt,
                                     self.universe)
        self.recorder = Recorder(cfg, self.store, self.tg, self.fmt, self.card)
        self.bundles = BundleCache()
        self.send_min = cfg.float("grades", "send_min")
        self.watch_min = cfg.float("grades", "watch_min")
        self.c_min = cfg.float("grades", "c")
        self.confirm_buffer = cfg.float("trigger", "confirm_buffer_atr")
        self.menu = ContractMenu(cfg, self.hard)
        self.score_v2 = ScoreV2(cfg)
        self.guard = StrategyGuard(cfg, self.store, self.filters, self.tg)
        self.v27_circuit_breakers = V27CircuitBreakers(cfg, self.store, self.calendar)
        self.risk_cards = RiskCards(cfg)
        self.sell_puts = SellPuts(cfg, self.store, self.chain, self.hard, self.ivr, self.tg, self.fmt,
                                  self.universe)
        self.late_atr = cfg.float("trigger", "late_alert_atr")
        self.late_action = cfg.str("trigger", "late_alert_action").strip().lower()
        if self.late_action not in ("off", "mark", "skip"):
            raise ConfigError("[trigger] late_alert_action must be off, mark or skip, got %r" % self.late_action)
        self.trigger_tf = cfg.str("trigger", "trigger_tf")
        self.send_watch = cfg.bool("telegram", "send_watch_alerts")
        self.send_tech = cfg.bool("telegram", "send_tech_alerts")
        self.volume_fallback = cfg.bool("engines", "volume_fallback")
        self.level_fallback = cfg.bool("engines", "level_fallback")
        self.direction_fallback = cfg.bool("engines", "direction_fallback")
        self.mirror_fallback = cfg.bool("engines", "mirror_fallback")
        self.send_details = cfg.bool("telegram", "send_details")
        self.stop_before_close = cfg.float("session", "stop_new_alerts_min_before_close")
        self.first_after_open = cfg.float("session", "first_alert_min_after_open")
        self.refresh_time = cfg.str("events", "refresh_time")
        self.summary_time = cfg.str("telegram", "daily_summary_time")
        self.refresh_on_start = cfg.bool("events", "refresh_on_startup")
        self._last_detection = {}
        self._data_gap_logged = set()
        self._tech_sent = {}
        self._watch_sent = {}
        self._done_today = set()
        self._send_lock = asyncio.Lock()
        self.min_spread_samples = cfg.int("kill_switch", "min_spread_samples")
        self._background = []
        self.last_funnel = {}
        self._cycle_spreads = {}
        self.last_spread_state = None
        self.confirm_tf = cfg.str("trigger", "confirm_tf")
        self.atr_period = cfg.int("indicators", "atr_period")

    # ------------------------------------------------------------------------------------------------ startup / idle
    async def startup(self):
        if self.refresh_on_start:
            await self.refresh_events()
        if self.bot.theta_ready:
            self.start_backfills()
        logger.info("IV history coverage: %s", self.ivr.coverage())

    def start_backfills(self):
        """Option volume (five-day average) and IV history in the background, so the minute cycle never waits."""
        async def job():
            await self.flow.volume_backfill()
            await self.ivr.backfill()
        self._background = [t for t in self._background if not t.done()]
        if not self._background:
            self._background.append(asyncio.create_task(job()))

    async def refresh_events(self):
        from tools.update_events import refresh
        try:
            summary = await asyncio.to_thread(refresh, self.cfg)
            logger.info("Events refreshed: %s", summary)
        except Exception as exc:  # network sources can fail in many ways; the last good file stays in use
            logger.error("Events refresh failed, keeping the last file: %s", exc)
            await self.tg.admin("Events refresh failed: %s" % exc)
        self.events.reload()

    async def idle_tasks(self, now):
        today = now.date()
        hhmm = now.strftime("%H:%M")
        if (self.calendar.is_session(today) and "09:00" <= hhmm < "09:30" and self.bars.session_day != today and
                ("reload", today) not in self._done_today and await self.ib.ensure_connected()):
            logger.info("New session %s: topping up history and reloading bars before the open", today)
            await self.ib.backfill_all()
            self.bars.load_history()
            self.bundles = BundleCache()
            await self.ib.subscribe_live()
            self._done_today.add(("reload", today))
        sell_key = ("sell_puts", today)
        if self.calendar.is_session(today) and sell_key not in self._done_today and "10:00" <= hhmm < "15:30":
            # 7b is a 30-45 DTE credit strategy: one pass a session, after the open has settled
            try:
                opened = await self.sell_puts.scan(now)
                closed = await self.sell_puts.update(now)
                if opened or closed:
                    logger.info("7b: opened %s, closed %s", opened or "none", closed or "none")
            except Exception:
                logger.exception("7b pass failed")
            self._done_today.add(sell_key)
        guard_key = ("strategy_guard", today)
        if self.calendar.is_session(today) and guard_key not in self._done_today and hhmm >= "16:30":
            # after the close, when the day's trades have been settled by the state machine
            try:
                killed = await self.guard.sweep()
                if killed:
                    logger.error("Strategy guard disabled: %s", ", ".join(str(f) for f in killed))
            except Exception:
                logger.exception("Strategy guard sweep failed")
            self._done_today.add(guard_key)
        close_key = ("session_close", today)
        if self.calendar.is_session(today) and close_key not in self._done_today and self.bars.session_day == today \
                and now >= self.calendar.open_close(today)[1] + timedelta(seconds=30):
            # audit F16: the last minute of the session never completes on its own (no next bar), so its bar is taken
            # as completed and the open signals get one pass on the closing bars, 30 s after the close (inside the
            # stop's read window, so the closing 15m bar's contract stop is tested like any other)
            self._done_today.add(close_key)
            count = self.bars.close_session(self.calendar.open_close(today)[1].timestamp())
            logger.info("Session close: last 1-minute bar completed for %d symbols; final signal pass", count)
            await self.signals.update(quotes=self.bot.theta_ready)
        if (self.calendar.is_session(today) and hhmm >= self.summary_time and
                self.store.kv_get("summary_day") != today.isoformat()):
            self.store.kv_set("summary_day", today.isoformat())
            # after the close: expire untriggered signals and close contracts that expired today
            await self.signals.update(quotes=self.bot.theta_ready)
            await self.recorder.daily_summary(today)
        report_key = ("daily_report", today)
        if (self.calendar.is_session(today) and hhmm >= self.recorder.daily_report_time and
                report_key not in self._done_today and self.store.kv_get("daily_report_day") != today.isoformat()):
            # after the block above, which has already closed what ended today. One try per start: the day is
            # stored only when every channel got the image, so a failed send is tried again at the next start
            self._done_today.add(report_key)
            if await self.recorder.daily_report(today):
                self.store.kv_set("daily_report_day", today.isoformat())
        if hhmm >= self.refresh_time and ("events", today) not in self._done_today and hhmm < "09:30":
            self._done_today.add(("events", today))
            await self.refresh_events()
        weekly_key = ("weekly", today)
        if now.strftime("%a").upper()[:3] == self.recorder.weekly_day and hhmm >= self.recorder.weekly_time and \
                weekly_key not in self._done_today:
            self._done_today.add(weekly_key)
            path, lines = self.recorder.weekly_report()
            await self.tg.admin("Weekly report %s\n%s" % (path, "\n".join(lines[:40])))
            # the image for the channels: the session days from Monday to today
            week = [today - timedelta(days=back) for back in range(today.weekday(), -1, -1)]
            sessions = [day for day in week if self.calendar.is_session(day)]
            if self.store.kv_get("weekly_report_day") != today.isoformat() and \
                    await self.recorder.weekly_image_report(sessions):
                self.store.kv_set("weekly_report_day", today.isoformat())
        if self.bot.theta_ready and not self.ivr.running and ("iv", today, now.hour) not in self._done_today:
            self._done_today.add(("iv", today, now.hour))
            self.start_backfills()

    async def ensure_history(self, now):
        """Audit F18: when the 09:00-09:30 reload was missed (IBKR down or waiting for login) the day would run without
        the previous session's bars. Checked once a day while the market is open: if the previous session is missing
        from the daily history, the same reload as before the open runs once, as soon as IBKR answers."""
        today = now.date()
        if ("reload", today) in self._done_today or ("history_ok", today) in self._done_today:
            return
        previous = self.calendar.previous_sessions(today, 1)
        last_daily = self.bars.last_daily_date()
        if not previous or (last_daily is not None and last_daily >= previous[-1]):
            self._done_today.add(("history_ok", today))
            return
        if not await self.ib.ensure_connected():
            return
        logger.warning("Previous session %s missing from the bars (last %s): reloading history now", previous[-1],
                       last_daily)
        self._done_today.add(("reload", today))
        await self.ib.backfill_all()
        self.bars.load_history()
        self.bundles = BundleCache()
        await self.ib.subscribe_live()

    async def shutdown(self):
        for task in self._background:
            task.cancel()

    # ------------------------------------------------------------------------------------------------ cycle
    async def run_cycle(self, minute, stale, late, kill_on, kill_reasons):
        t0 = time.perf_counter()
        regime = self.regime.classify(self.bars, self.ib)
        now = CLOCK.now()
        candidates = []
        detections_total = 0
        self._cycle_spreads = {}
        for symbol in self.universe.alert_symbols():
            if symbol in stale or symbol in late:
                reason = "DATA_UNAVAILABLE"
                if symbol not in self._data_gap_logged:
                    self._data_gap_logged.add(symbol)
                    self._record({
                        "symbol": symbol, "direction": None, "engine": None, "setup_tf": None, "level": None,
                        "score": None, "grade": None, "decision": "WATCH", "reasons": [reason], "axes": {},
                        "contract": None, "gates": [{"gate": "underlying_data", "ok": False,
                                                    "reason": reason, "stale": symbol in stale,
                                                    "late": symbol in late}],
                    })
                continue
            self._data_gap_logged.discard(symbol)
            try:
                found = await self._technical(symbol, regime)
            except Exception:  # one symbol must never stop the cycle
                logger.exception("Technical stage failed for %s", symbol)
                continue
            if found is None:
                continue
            ctx, dres, count = found
            detections_total += count
            if dres is not None:
                candidates.append((ctx, dres))
        tech_s = time.perf_counter() - t0
        results = []
        if candidates and self.bot.theta_ready:
            results = await asyncio.gather(*(self._evaluate(ctx, dres, regime, kill_on, kill_reasons, now)
                                             for ctx, dres in candidates), return_exceptions=True)
            for item in results:
                if isinstance(item, Exception):
                    logger.error("Candidate evaluation failed", exc_info=item)
        elif candidates:
            for ctx, dres in candidates:
                setup = dres.setup
                entry_mode = "early_5m" if setup.setup_tf.lower() == "5m" else "confirmed_15m"
                audit = build_route_audit(
                    self.v27_router, ctx.biases, dres.direction, entry_mode,
                    regime=regime.label, now=now, engine=setup.engine,
                )
                self._record({
                    "symbol": ctx.symbol, "direction": dres.direction, "engine": setup.engine,
                    "setup_tf": setup.setup_tf, "level": setup.level, "score": None, "grade": None,
                    "decision": "WATCH", "reasons": ["DATA_UNAVAILABLE"],
                    "axes": {key: [vote, note] for key, (vote, note) in dres.axes.items()},
                    "contract": None, "gates": [
                        {"gate": "v27_bucket_routes", "mode": "SHADOW", **audit},
                        {"gate": "options_data", "ok": False, "reason": "DATA_UNAVAILABLE"},
                    ],
                })
        await self.signals.update(quotes=self.bot.theta_ready)
        # spread of each symbol's selected contract against the same symbol's history (kill switch)
        self.last_spread_state = None
        if len(self._cycle_spreads) >= self.min_spread_samples:
            self.last_spread_state = self.bot.kill.spread_state(self._cycle_spreads)
        self.bot.kill.record_spreads(self._cycle_spreads)
        decisions = {}
        for item in results:
            if isinstance(item, dict):
                decisions[item["decision"]] = decisions.get(item["decision"], 0) + 1
        summary = "regime %s | detections %d | candidates %d | %s | tech %.2fs total %.2fs" % (
            regime.label, detections_total, len(candidates),
            ", ".join("%s %d" % kv for kv in sorted(decisions.items())) or "no options stage",
            tech_s, time.perf_counter() - t0)
        return {"summary": summary}

    async def _technical(self, symbol, regime):
        """Filters, engines and the direction gate for one symbol. Returns (ctx, direction result or None, count)."""
        info = self.universe.get(symbol)
        ctx = SymbolContext(symbol, info, self.bars, self.ib, self.cfg, self.bundles)
        if not ctx.ok:
            return None
        detections = self._active_detections(self.filters.run(ctx, regime.returns))
        self._store_detections(symbol, detections)
        dres = self._decide(ctx, detections, regime)
        # fallbacks run only when the step before found no candidate, so they never replace one found before them
        fallback, used = None, detections
        if dres is None and self.volume_fallback:
            # volume fallback: the E2 breakouts run again without their volume floor (volume still sets their
            # strength and the score)
            used = self._active_detections(self.filters.run(ctx, regime.returns, relax_volume=True))
            dres, fallback = self._decide(ctx, used, regime), "volume fallback"
        if dres is None and self.level_fallback:
            # level fallback: horizontal resistance and support breaks on the 1H and 15m charts
            breaks = self.filters.intraday_level_breaks(ctx)
            if breaks:
                used = used + breaks
                dres, fallback = self._decide(ctx, used, regime), "level fallback"
        if dres is None and self.direction_fallback:
            # direction fallback: consolidation keeps only the stronger direction; when that one was rejected, the
            # other direction's setup is judged on its own, independently of legacy trend filters
            strong = next((k for k, v in self.engines.consolidate(symbol, used).items() if v is not None and v.conflict),
                          None)
            if strong:
                weaker = [d for d in used if not (d.direction == strong and d.role == "entry")]
                dres = self._decide(ctx, weaker, regime)
                fallback = "direction fallback"
        if dres is None and self.mirror_fallback:
            # The first mirror step is used only when no earlier direction was confirmed.
            mirrors = self._active_detections(self.filters.put_mirrors(ctx, 1))
            if mirrors:
                used = used + mirrors
                judged = [d for d in used if d.role != "entry"] + mirrors
                dres, fallback = self._decide(ctx, judged, regime), "mirror fallback"
        if dres is None and self.mirror_fallback:
            # second mirror step: the PUT twins of filters 19, 21, 22 and 24 (latest p.6 E3 "reversal from resistance
            # after confirmation"; original p.6 E4 "price and flow determine direction"), the only entries judged here
            # and only after the first step found nothing, so they never change what it finds
            mirrors = self._active_detections(self.filters.put_mirrors(ctx, 2))
            if mirrors:
                used = used + mirrors
                judged = [d for d in used if d.role != "entry"] + mirrors
                dres, fallback = self._decide(ctx, judged, regime), "mirror fallback"
        if dres is not None:
            if fallback:
                dres.extra["fallback"] = fallback
                self._store_detections(symbol, [d for d in used if d not in detections])
            await self._tech_alert(ctx, dres)
        return ctx, dres, len(detections)

    @staticmethod
    def _active_detections(detections):
        """Exclude legacy 4H detections from the production v2.7 path."""
        return [detection for detection in detections if detection.tf.lower() != "4h"]

    def _decide(self, ctx, detections, regime):
        """Engine consolidation and the direction gate. Returns the direction result, or None without a candidate."""
        setups = self.engines.consolidate(ctx.symbol, detections)
        if not setups["CALL"] and not setups["PUT"]:
            return None
        rs = next((d.direction for d in detections if d.fid == 1), None)
        dres = self.gate.decide(ctx, setups, regime, rs)
        for setup in (setups["CALL"], setups["PUT"]):
            if setup is not None:
                setup.context = setup.context + [d for d in detections if d.fid == 1]
        return dres if dres.direction in ("CALL", "PUT") else None

    def _store_detections(self, symbol, detections):
        rows = []
        ts = int(time.time())
        for d in detections:
            key = (symbol, d.fid, d.direction, d.tf)
            signature = (round(d.level or 0, 2), d.provisional)
            if self._last_detection.get(key) == signature:
                continue
            self._last_detection[key] = signature
            rows.append((ts, symbol, d.fid, d.engine, d.direction, d.tf, d.level, d.strength, 1 if d.provisional else 0,
                         d.note))
        self.store.add_detections(rows)

    async def _tech_alert(self, ctx, dres):
        """Milestone 1 trial technical alert on the test channel (admin chat), once per setup per 30 minutes."""
        if not self.send_tech:
            return
        setup = dres.setup
        key = (ctx.symbol, dres.direction, setup.primary.fid)
        last = self._tech_sent.get(key, 0)
        if time.time() - last < self.hard.dedup_min * 60:
            return
        self._tech_sent[key] = time.time()
        right = self.fmt.labels["right"][dres.direction]
        setup_en, setup_ar = self.fmt.setup_names(setup)
        axes_en = ", ".join("%s %+d" % (k, v[0]) for k, v in dres.axes.items())
        text = self.fmt.render("tech_test", {
            "symbol": ctx.symbol, "right_en": right["en"], "right_ar": right["ar"], "setup_en": setup_en,
            "setup_ar": setup_ar, "setup_tf": setup.setup_tf, "level": fmt_price(setup.level), "price": fmt_price(ctx.price),
            "bull": dres.bull, "bear": dres.bear, "axes_en": axes_en})
        await self.tg.send("admin", "tech", text)

    # ------------------------------------------------------------------------------------------------ options stage
    async def _evaluate(self, ctx, dres, regime, kill_on, kill_reasons, now):
        setup = dres.setup
        direction = dres.direction
        symbol = ctx.symbol
        info = ctx.info
        root = info.option_roots[0]
        record = {"symbol": symbol, "direction": direction, "engine": setup.engine, "setup_tf": setup.setup_tf,
                  "level": setup.level, "score": None, "grade": None, "decision": "AVOID", "reasons": [],
                  "axes": {}, "contract": None, "gates": []}
        if symbol == "MSTR":
            record["gates"].append({
                "gate": "symbol_risk_rating",
                "rating": self.mstr_risk_rating,
                "classification": "HIGH_RISK",
            })
        entry_mode = "early_5m" if setup.setup_tf.lower() == "5m" else "confirmed_15m"
        route_audit = build_route_audit(
            self.v27_router,
            ctx.biases,
            direction,
            entry_mode,
            regime=regime.label,
            now=now,
            engine=setup.engine,
        )
        record["gates"].append({
            "gate": "v27_bucket_routes",
            "mode": "ACTIVE" if self.v27_routing_enabled else "SHADOW",
            "configured_enabled": self.v27_routing_enabled,
            **route_audit,
        })
        chain, results = await self.chain.fetch(root, self.selector.max_dte())
        if not chain:
            failed = [r for r in results if not r.ok]
            record["reasons"].append("no option chain (%s)" % ", ".join(
                "%s %s" % (r.endpoint.rsplit("/", 1)[-1], r.error_name) for r in failed) if failed else "empty")
            if self.v27_routing_enabled:
                record["decision"] = "WATCH"
                record["reasons"].append("DATA_UNAVAILABLE")
            return self._record(record)
        # Cache the pre-selection CTG estimate so a contract failing G09 is never selected for an alert.
        ctg_results = {}
        circuit_results = {}

        def circuit_gate(tier):
            cache_key = (setup.engine, tier, now.date())
            if cache_key not in circuit_results:
                circuit_results[cache_key] = self.v27_circuit_breakers.gate(setup.engine, tier, now)
            return circuit_results[cache_key]

        def candidate_contract_filter(tt, row):
            event_reason = self.events.blocking_reason(symbol, tt, now, exp_date(row["expiration"]))
            if event_reason is not None:
                return False, "event_expiry"
            if not self.v27_routing_enabled:
                return True, None
            tier = self.selector.tier_rules.classify(row.get("delta"))
            if tier is None:
                return False, "v27_tier_ineligible"
            circuit_reason = circuit_gate(tier)
            if circuit_reason is not None:
                return False, circuit_reason
            contract_plan = self.risk.plan(ctx, setup, tt, row, now, [], [])
            if contract_plan is None:
                return False, "measurable_invalidation"
            ctg_contract = dict(row)
            ctg_contract["underlying"] = ctg_contract.get("underlying") or ctx.price
            result = evaluate_ctg(
                ctg_contract,
                contract_plan,
                now,
                self._v27_horizon_days(tt, now),
                risk_free_rate=self.risk.rate,
                max_quote_age_seconds=self.hard.max_chain_age,
                **self.v27_ctg,
            )
            ctg_results[(tt, row["key"])] = (contract_plan, result)
            return result.passed, result.reason

        trade_type, best, funnel, rejections = self.selector.select(chain, direction, setup.setup_tf, root, ctx.price,
                                                                    keep_if=candidate_contract_filter,
                                                                    v27_eligible_only=self.v27_routing_enabled)
        if not best:
            trade_type, best, funnel, rejections = self.selector.select(chain, direction, setup.setup_tf, root,
                                                                        ctx.price,
                                                                        keep_if=candidate_contract_filter,
                                                                        v27_eligible_only=self.v27_routing_enabled)
        record["gates"].append({"funnel": funnel, "rejections": rejections})
        flow = self.flow.chain_metrics(symbol, chain, direction, ctx.day_fraction,
                                       self.calendar.minutes_since_open(now))
        self._store_detections(symbol, flow.detections)
        if dres.extra.get("fallback"):
            record["reasons"].append(dres.extra["fallback"])
        # fallback candidates stay out of the kill switch's spread sample, which keeps it as before. The sample never
        # takes a same-day contract: each symbol is compared with its own usual spread, built on the 1-7 and 8-30 day
        # contracts, and a same-day spread is wider (Oct 19)
        elif best:
            sample = best[0]
            if trade_type == "zero_dte":
                _t, normal, _f, _r = self.selector.select(chain, direction, setup.setup_tf, root, ctx.price,
                                                          keep_if=candidate_contract_filter, skip=("zero_dte",),
                                                          v27_eligible_only=self.v27_routing_enabled)
                sample = normal[0] if normal else None
            if sample is not None and spread_pct(sample) is not None:
                self._cycle_spreads[symbol] = spread_pct(sample)
        if not best:
            record["reasons"].append("no contract passed the contract gates %s" % rejections)
            if self.v27_routing_enabled:
                record["decision"] = "WATCH"
                record["gates"].append({
                    "gate": "v27_independent_bucket_evaluation",
                    "results": [
                        {
                            "bucket": bucket,
                            "status": "BLOCK",
                            "reason": "NO_ELIGIBLE_CONTRACT",
                            "route": route_audit["routes"][bucket],
                            "contract": None,
                            "gates": rejections,
                        }
                        for bucket in BUCKETS
                    ],
                })
            return self._record(record)
        # the best contract without an open signal: never two open signals on one contract, while the symbol's other
        # contracts stay open to new signals (Ayman, Oct 16)
        contract = next((c for c in best if not self.hard.open_signal(c["key"])), best[0])
        record["contract"] = describe(contract)
        await self.flow.trade_side(flow, best, direction, root)
        iv_now = self.ivr.current(chain.values())
        iv_rank = self.ivr.rank(symbol, iv_now)
        levels_above = [lv for lv, _t in patterns.horizontal_levels(
            ctx.daily, "resistance", 5, 5, 120, 0.5 * (ctx.atr_d or 0), 2)]
        levels_below = [lv for lv, _t in patterns.horizontal_levels(
            ctx.daily, "support", 5, 5, 120, 0.5 * (ctx.atr_d or 0), 2)]
        confirm_ok = self._confirmed(ctx, setup)
        earnings = self.events.next_earnings(symbol, now.date())

        def assess(tt, con):
            """Plan, candidate gates (the caller adds dedup) and score of one contract."""
            con_plan = self.risk.plan(ctx, setup, tt, con, now, levels_above, levels_below)
            # clear_direction was removed on 2026-11-07 (Phase 2, 2.2): it compared dres.direction with the
            # direction taken from dres above, so it could never fail, and it rejected 0 of 90,123 candidates.
            # measurable_invalidation was proposed for removal in the same item and kept: it rejected 753
            # candidates in October and was the sole reason on 458 of them. See options/gates.py.
            con_gates = [self.hard.fresh_underlying(self.ib.tick_age_s(symbol)),
                         self.hard.event_risk(symbol, tt, now, exp_date(con["expiration"])),
                         self.hard.invalidation(con_plan)]
            con_gates.extend(
                GateResult(name, True, name == "spread" and bool(con.get("soft")), note)
                for name, note in con.get("gate_notes", ())
            )
            if dres.extra.get("flow_needed"):
                # no technical confirmation passed the direction gate: options flow is the remaining one
                flow_ok = flow.bias == (1 if direction == "CALL" else -1)
                con_gates.append(GateResult("confirmation", flow_ok, False,
                                            "options flow %s the setup (no volume or momentum confirmation)" % (
                                                "confirms" if flow_ok else "does not confirm")))
            # the event penalty only when the contract is still open on the earnings day: a contract that expires
            # before it carries no earnings risk (both files reject holding long premium THROUGH earnings)
            near = earnings is not None and (earnings[0] - now.date()).days <= 10 and \
                earnings[0] <= exp_date(con["expiration"])
            con_score = self.scorer.score(ctx, setup, dres, regime, con, tt, flow, confirm_ok, near)
            if self.v27_routing_enabled:
                tier = con.get("tier") or self.selector.tier_rules.classify(con.get("delta"))
                con_gates.append(GateResult("v27_tier", tier is not None, False,
                                            "tier %s" % (tier or "UNCLASSIFIED")))
                circuit_reason = circuit_gate(tier)
                con_gates.append(GateResult(
                    "v27_circuit_breaker",
                    circuit_reason is None,
                    False,
                    circuit_reason or "no v2.7 circuit breaker active",
                ))
                ctg_cached = ctg_results.get((tt, con["key"]))
                ctg_result = ctg_cached[1] if ctg_cached is not None else None
                if ctg_result is None and con_plan is not None:
                    ctg_contract = dict(con)
                    ctg_contract["underlying"] = ctg_contract.get("underlying") or ctx.price
                    ctg_result = evaluate_ctg(
                        ctg_contract,
                        con_plan,
                        now,
                        self._v27_horizon_days(tt, now),
                        risk_free_rate=self.risk.rate,
                        max_quote_age_seconds=self.hard.max_chain_age,
                        **self.v27_ctg,
                    )
                con_gates.append(GateResult("v27_ctg", bool(ctg_result and ctg_result.passed), False,
                                            ctg_result.reason if ctg_result else "CTG_NO_RISK_PLAN"))
                score_floor = self._v27_score_floor(regime.label)
                if score_floor is None:
                    con_gates.append(GateResult(
                        "v27_score_floor", False, False,
                        "score threshold unresolved for regime %s" % regime.label,
                    ))
                else:
                    con_gates.append(GateResult(
                        "v27_score_floor", con_score.total >= score_floor, False,
                        "score %.1f (minimum %.0f)" % (con_score.total, score_floor),
                    ))
                if setup.engine == "E4":
                    con_gates.append(GateResult(
                        "v27_e4_score_floor", con_score.total >= self.v27_e4_min_score, False,
                        "score %.1f (provisional minimum %.0f)" % (
                            con_score.total, self.v27_e4_min_score),
                    ))
                contract_gate_results = {gate.name: gate.ok for gate in con_gates}
                required_contract_gates = {
                    "fresh_chain", "executable", "liquidity", "spread", "contract_fit",
                    "v27_tier", "v27_ctg",
                }
                route = route_contract(
                    self.v27_router,
                    ctx.biases,
                    direction,
                    int(con.get("dte", -1)),
                    entry_mode,
                    score=con_score.total,
                    regime=regime.label,
                    now=now,
                    engine=setup.engine,
                    contract_gates_passed=not con.get("soft") and all(
                        contract_gate_results.get(name, False) for name in required_contract_gates
                    ),
                )
                con_gates.append(GateResult(
                    "v27_route",
                    route.status == "ALLOW",
                    False,
                    "%s %s: %s" % (route.bucket, route.status, route.reason),
                ))
            return con_plan, con_gates, con_score, near

        if self.v27_routing_enabled:
            bucket_results = []
            for bucket in BUCKETS:
                evaluation = {
                    "bucket": bucket,
                    "status": "WATCH",
                    "reason": "NO_ELIGIBLE_CONTRACT",
                    "contract": None,
                    "score": None,
                    "tier": None,
                    "gates": [],
                }
                found_bucket_candidate = False
                for alt in self.selector.order_for(setup.setup_tf, root):
                    if bucket == "0DTE" and (alt != "zero_dte" or not self.selector.zero_dte_allowed(root, now)):
                        continue
                    _type, bucket_contracts, _funnel, bucket_rejections = self.selector.select(
                        chain,
                        direction,
                        setup.setup_tf,
                        root,
                        ctx.price,
                        only=alt,
                        keep_if=candidate_contract_filter,
                        v27_eligible_only=True,
                        only_bucket=bucket,
                    )
                    if not bucket_contracts:
                        if bucket_rejections:
                            evaluation["gates"] = [
                                {"name": name, "ok": False, "reason": "rejected %d contract(s)" % count}
                                for name, count in sorted(bucket_rejections.items())
                            ]
                        continue
                    for bucket_contract in bucket_contracts:
                        if self.hard.open_signal(bucket_contract["key"]):
                            continue
                        found_bucket_candidate = True
                        bucket_plan, bucket_gates, bucket_score, _bucket_near = assess(alt, bucket_contract)
                        dedup_gate = self.hard.dedup(
                            symbol, direction, setup.engine, bucket_score.total, setup.level, bucket_contract["key"]
                        )
                        all_gates = bucket_gates + [dedup_gate]
                        route_gate = next((gate for gate in bucket_gates if gate.name == "v27_route"), None)
                        eligible = (
                            confirm_ok
                            and bucket_score.total >= self.send_min
                            and not bucket_contract.get("soft")
                            and all(gate.ok for gate in all_gates)
                        )
                        evaluation = {
                            "bucket": bucket,
                            "status": "ALLOW" if eligible else (
                                "WATCH" if route_gate is not None and not route_gate.ok else "BLOCK"
                            ),
                            "reason": None if eligible else "; ".join(
                                gate.name + ": " + gate.note for gate in all_gates if not gate.ok
                            ) or ("trigger_not_confirmed" if not confirm_ok else "score_or_soft_spread"),
                            "contract": describe(bucket_contract),
                            "score": bucket_score.total,
                            "tier": bucket_contract.get("tier"),
                            "dte": bucket_contract.get("dte"),
                            "trade_type": alt,
                            "target1": bucket_plan.get("target1") if bucket_plan else None,
                            "underlying_stop": bucket_plan.get("invalidation") if bucket_plan else None,
                            "gates": [
                                {"name": gate.name, "ok": gate.ok, "reason": gate.note}
                                for gate in all_gates
                            ],
                        }
                        if eligible:
                            break
                    if evaluation["status"] == "ALLOW":
                        break
                if not found_bucket_candidate and evaluation["reason"] == "NO_ELIGIBLE_CONTRACT":
                    evaluation["status"] = "BLOCK"
                bucket_results.append(evaluation)
            record["gates"].append({"gate": "v27_independent_bucket_evaluation", "results": bucket_results})
            record["gates"].append({
                "gate": "v27_drawdown_ablation",
                "mode": "OBSERVE_ONLY",
                "results": self.v27_circuit_breakers.ablation_drawdown(setup.engine),
            })

        def next_band(exclude):
            """The first trade type of the order, other than `exclude`, whose contract can be sent now:
            (trade_type, contract, plan, gates, score), or None."""
            choices = []
            for alt in self.selector.order_for(setup.setup_tf, root):
                alt_buckets = BUCKETS if self.v27_routing_enabled else (None,)
                for alt_bucket in alt_buckets:
                    if alt in exclude or (alt, alt_bucket) in exclude:
                        continue
                    _t, alt_best, _f, _r = self.selector.select(
                        chain,
                        direction,
                        setup.setup_tf,
                        root,
                        ctx.price,
                        only=alt,
                        keep_if=candidate_contract_filter,
                        v27_eligible_only=self.v27_routing_enabled,
                        only_bucket=alt_bucket,
                    )
                    if not alt_best:
                        continue
                    alt_con = next((c for c in alt_best if not self.hard.open_signal(c["key"])), alt_best[0])
                    a_plan, a_gates, a_score, _near = assess(alt, alt_con)
                    a_gates.append(self.hard.dedup(symbol, direction, setup.engine, a_score.total, setup.level,
                                                   alt_con["key"]))
                    if a_score.total < self.send_min or alt_con.get("soft") or not all(g.ok for g in a_gates):
                        continue
                    quality = (spread_pct(alt_con) if spread_pct(alt_con) is not None else float("inf"),
                               -((alt_con.get("open_interest") or 0) + (alt_con.get("volume") or 0)))
                    choices.append((quality, alt, alt_con, a_plan, a_gates, a_score))
            if not choices:
                return None
            _quality, alt, alt_con, a_plan, a_gates, a_score = min(choices, key=lambda item: item[0])
            return alt, alt_con, a_plan, a_gates, a_score

        plan, gates, score, _near = assess(trade_type, contract)
        gates.append(self.hard.dedup(symbol, direction, setup.engine, score.total, setup.level, contract["key"]))
        # the order is same-day first, then the 1-7, 8-30 and 31-90 day bands (Bader: 0DTE like everything else and
        # all expiries, call Oct 18; the 1-7 band before 8-30, Oct 16). When the chosen contract cannot be sent, the
        # next band's contract is used if it can, so the band order never costs a signal
        if confirm_ok and not (score.total >= self.send_min and not contract.get("soft") and all(g.ok for g in gates)):
            current_bucket = bucket_for_dte(contract.get("dte", -1)) if self.v27_routing_enabled else None
            excluded = ((trade_type, current_bucket),) if self.v27_routing_enabled else (trade_type,)
            choice = next_band(excluded)
            if choice is not None:
                trade_type, contract, plan, gates, score = choice
                record["contract"] = describe(contract)
                record["reasons"].append("band fallback %s" % trade_type)
        record.update({"score": score.total, "grade": score.grade,
                       "axes": {k: [round(v[0], 1), v[1]] for k, v in score.axes.items()}})
        route_audit = build_route_audit(
            self.v27_router,
            ctx.biases,
            direction,
            entry_mode,
            score=score.total,
            regime=regime.label,
            now=now,
            engine=setup.engine,
        )
        record["gates"][0].update(route_audit)
        record["gates"][0]["mode"] = "ACTIVE" if self.v27_routing_enabled else "SHADOW"
        record["gates"].extend([{"gate": g.name, "ok": g.ok, "note": g.note} for g in gates])
        record["reasons"].extend(["penalty %s -%.0f" % p for p in score.penalties])
        failed = [g for g in gates if not g.ok]
        missing = []
        if not confirm_ok:
            missing.append("trigger")
        if flow.bias != (1 if direction == "CALL" else -1):
            missing.append("flow")
        if score.total < self.send_min:
            missing.append("score")
        if contract.get("soft"):
            missing.append("spread")
        if setup.provisional and not confirm_ok:
            missing.append("provisional")
        window_ok = self._alert_window_ok(info, now)
        # "Don't chase": is the price already past the trigger this alert tells the reader to wait for?
        # Recorded on every candidate whatever the action, so the question stays measurable.
        # Score v2, shadow only: every candidate gets a verdict in its `reasons` and nothing reads it.
        try:
            to_close = self.calendar.minutes_to_close(now, ctx.info.late_close)
            v2 = self.score_v2.assess(symbol, contract, trade_type, ctx.price,
                                      regime_label=getattr(regime, "label", None), minutes_to_close=to_close)
            if v2:
                record["reasons"].append(v2["note"])
        except Exception:  # a shadow score must never affect a live alert
            logger.exception("Score v2 failed for %s", symbol)
        late_alert, late_pct, late_atr = self._lateness(ctx.price, plan, direction)
        # Persisted through `reasons`, not as record keys: _record writes a fixed column tuple, so a new key
        # would be silently dropped and this question would stay unmeasurable. `reasons` is a JSON list.
        record.update({"late": late_alert, "late_pct": late_pct, "late_atr": late_atr})
        record["reasons"].append("chase: %.2f%% (%.2f ATR) past the trigger" % (late_pct, late_atr)
                                 if late_alert else "chase: on time")
        # The IV-Rank rejection was removed on 2026-11-07 (Phase 2, decision C). It had been inert since
        # 15 October ([iv_rank] hard_reject = false), so no October decision changes. IV Rank is still measured
        # and still shown in the alert details; it no longer rejects anything or moves the score.
        route_failure = next((gate for gate in failed if gate.name.startswith("v27_")), None)
        if route_failure:
            record["decision"] = "WATCH"
            record["reasons"].append(route_failure.note)
            await self._send_watch(ctx, setup, score, [route_failure.note])
        elif failed:
            record["decision"] = "AVOID"
            record["reasons"].extend(["gate %s: %s" % (g.name, g.note) for g in failed])
        elif kill_on:
            record["decision"] = "BLOCKED"
            record["reasons"].append("kill switch: %s" % "; ".join(kill_reasons))
        elif not window_ok:
            record["decision"] = "BLOCKED"
            record["reasons"].append("outside the alert window")
        elif late_alert and self.late_action == "skip":
            record["decision"] = "BLOCKED"
            record["reasons"].append("don't chase: price is already %.2f%% (%.2f ATR) past the trigger"
                                     % (late_pct, late_atr))
        # a setup on a forming bar (provisional) counts once a completed confirm_tf bar closed beyond its level
        elif score.total >= self.send_min and confirm_ok and not contract.get("soft"):
            # candidates run concurrently: the caps check, the send and the insert happen one at a time
            async with self._send_lock:
                caps_ok, caps_note = self.risk.caps_ok(symbol, direction)
                if not caps_ok:
                    record["decision"] = "BLOCKED"
                    record["reasons"].append(caps_note)
                else:
                    sent = await self._send_entry(ctx, setup, dres, contract, trade_type, plan, score, flow,
                                                  regime, iv_rank, root, late=(late_alert, late_pct, late_atr),
                                                  chain=chain)
                    if not sent and trade_type == "zero_dte":
                        # a same-day quote that fails the final check gives way to the next band's contract, so the
                        # same-day first order never costs a signal (Oct 19)
                        choice = next_band(("zero_dte",))
                        if choice is not None:
                            trade_type, contract, plan, gates, score = choice
                            record["contract"] = describe(contract)
                            record.update({"score": score.total, "grade": score.grade,
                                           "axes": {k: [round(v[0], 1), v[1]] for k, v in score.axes.items()}})
                            record["reasons"].append("same-day quote check failed, band fallback %s" % trade_type)
                            sent = await self._send_entry(ctx, setup, dres, contract, trade_type, plan, score,
                                                          flow, regime, iv_rank, root,
                                                          late=(late_alert, late_pct, late_atr), chain=chain)
                    record["decision"] = "SENT" if sent else "CONFIRMED_NOT_SENT"
                    if not sent:
                        record["reasons"].append("re-check of the contract quote failed")
        elif score.total >= self.watch_min or (score.total >= self.send_min):
            record["decision"] = "WATCH"
            await self._send_watch(ctx, setup, score, missing)
        elif score.total >= self.c_min:
            record["decision"] = "RECORD"
        else:
            record["decision"] = "AVOID"
            record["reasons"].append("score below %.0f" % self.c_min)
        return self._record(record)

    def _record(self, record):
        ticker_valid, ticker_reason = self.universe.validate_alert_symbol(record.get("symbol"))
        if not ticker_valid:
            logger.error("Candidate blocked before persistence (%s)", ticker_reason)
            return record
        self.store.add_candidate((int(time.time()), record["symbol"], record["direction"], record["engine"],
                                  record["setup_tf"], record["level"], record["score"], record["grade"],
                                  record["decision"], json.dumps(record["reasons"]), json.dumps(record["axes"]),
                                  record["contract"], json.dumps(record["gates"], default=str)))
        logger.info("Candidate %s %s %s score %s (%s): %s%s", record["symbol"], record["direction"],
                    record["engine"], record["score"], record["grade"], record["decision"],
                    (" | " + "; ".join(record["reasons"][:3])) if record["reasons"] else "")
        return record

    @staticmethod
    def _v27_score_floor(regime_label):
        label = str(regime_label or "").upper()
        if label in ("TREND", "TREND_UP", "TREND_DOWN", "EXPANSION"):
            return 80.0
        if label in ("RANGE", "EVENT"):
            return 85.0
        return None

    def _v27_horizon_days(self, trade_type, now):
        if trade_type == "zero_dte":
            close = now.replace(hour=15, minute=45, second=0, microsecond=0)
            return max(1.0 / 390.0, (close - now).total_seconds() / (6.5 * 3600.0))
        return max(0.0, self.v27_hold_days.get(trade_type, 0.0))

    def _confirmed(self, ctx, setup):
        """A completed bar of [trigger] confirm_tf closed beyond the setup level by the confirmation buffer."""
        frame = ctx.m15 if self.confirm_tf == "15m" else self.bars.get(ctx.symbol, self.confirm_tf)
        if not len(frame) or setup.level is None or frame.index[-1].date() != self.bars.session_day:
            return False
        atr15 = ctx.atr_15 if self.confirm_tf == "15m" else last(atr(frame, self.atr_period))
        atr15 = atr15 or 0.0
        close = float(frame["close"].iloc[-1])
        if setup.direction == "CALL":
            return close > setup.level + self.confirm_buffer * atr15
        return close < setup.level - self.confirm_buffer * atr15

    def _alert_window_ok(self, info, now):
        since_open = self.calendar.minutes_since_open(now)
        to_close = self.calendar.minutes_to_close(now, info.late_close)
        if since_open is None or to_close is None:
            return False
        return since_open >= self.first_after_open and to_close >= self.stop_before_close

    async def _send_watch(self, ctx, setup, score, missing):
        ticker_valid, ticker_reason = self.universe.validate_alert_symbol(ctx.symbol)
        if not ticker_valid:
            logger.error("WATCH alert blocked for invalid ticker (%s)", ticker_reason)
            return
        if not self.send_watch:
            return
        key = (ctx.symbol, setup.direction, setup.engine)
        if time.time() - self._watch_sent.get(key, 0) < self.hard.dedup_min * 60:
            return
        self._watch_sent[key] = time.time()
        right = self.fmt.labels["right"][setup.direction]
        setup_en, setup_ar = self.fmt.setup_names(setup)
        miss_en, miss_ar = self.fmt.missing_text(missing)
        text = self.fmt.render("watch", {
            "symbol": ctx.symbol, "right_en": right["en"], "right_ar": right["ar"], "score": "%.0f" % score.total,
            "grade": score.grade, "setup_en": setup_en, "setup_ar": setup_ar, "setup_tf": setup.setup_tf,
            "level": fmt_price(setup.level), "missing_en": miss_en, "missing_ar": miss_ar})
        await self.tg.send(ctx.info.channel, "watch", text)

    def _channel_for(self, ctx, setup):
        """Where this alert goes: the forward-test channel when the setup is entirely shadow strategies.

        A setup that mixes a shadow filter with a live one is a LIVE alert - the live filter would have
        produced it anyway, so hiding it would remove a subscriber alert rather than add a test one.
        """
        fids = {d.fid for d in setup.entries}
        if fids and fids <= self.filters.shadow:
            return "forward_test"
        return ctx.info.channel

    def _lateness(self, price, plan, direction):
        """How far the price has already run past the trigger level, at the moment of the decision.

        Returns (late, percent past, ATR15 past). `late` is True when the run-up is more than
        [trigger] late_alert_atr ATRs - with the default 0.0, any amount past the trigger counts. For a PUT
        "past" means below. This only measures; what is done about it is late_alert_action.
        """
        trigger = (plan or {}).get("trigger")
        atr15 = (plan or {}).get("atr15")
        if not price or trigger is None:
            return False, 0.0, 0.0
        past = (price - trigger) if direction == "CALL" else (trigger - price)
        if past <= 0:
            return False, 0.0, 0.0
        pct = past / trigger * 100.0 if trigger else 0.0
        in_atr = past / atr15 if atr15 else 0.0
        return in_atr > self.late_atr if atr15 else True, pct, in_atr

    async def _send_entry(self, ctx, setup, dres, contract, trade_type, plan, score, flow, regime, iv_rank, root,
                          late=(False, 0.0, 0.0), chain=None):
        ticker_valid, ticker_reason = self.universe.validate_alert_symbol(ctx.symbol)
        if not ticker_valid:
            logger.error("Entry alert blocked for invalid ticker (%s)", ticker_reason)
            return False
        quote = await self.chain.quote(root, contract["expiration"], contract["strike"], contract["right"])
        if not quote or not quote.get("bid") or not quote.get("ask"):
            return False
        fresh = dict(contract)
        fresh.update({"bid": quote["bid"], "ask": quote["ask"], "quote_ts": quote["quote_ts"]})
        for key in ("delta", "iv", "underlying"):
            if quote.get(key):
                fresh[key] = quote[key]
        age = age_s(fresh["quote_ts"])
        sp = spread_pct(fresh)
        spread_limit = self.hard.z_spread if int(contract.get("dte", -1)) == 0 else self.hard.spread_ok
        if age is None or age < 0 or age > self.hard.max_chain_age or sp is None or sp > spread_limit:
            logger.info("Entry for %s dropped at the final quote check (age %s, spread %s)", ctx.symbol, age, sp)
            return False
        tier = None
        now = CLOCK.now()
        if self.v27_routing_enabled:
            tier = self.selector.tier_rules.classify(fresh.get("delta"))
            if tier is None:
                logger.info("Entry for %s dropped: final quote delta is outside v2.7 tiers", ctx.symbol)
                return False
            strict_reason = self.selector.strict_contract_rejection(root, fresh)
            if strict_reason:
                logger.info("Entry for %s failed final v2.7 contract gate: %s", ctx.symbol, strict_reason)
                return False
            final_contract = dict(fresh)
            final_contract["underlying"] = final_contract.get("underlying") or ctx.price
            final_ctg = evaluate_ctg(
                final_contract,
                plan,
                now,
                self._v27_horizon_days(trade_type, now),
                risk_free_rate=self.risk.rate,
                max_quote_age_seconds=self.hard.max_chain_age,
                **self.v27_ctg,
            )
            if not final_ctg.passed:
                logger.info("Entry for %s failed final G09 quote validation: %s", ctx.symbol, final_ctg.reason)
                return False
        opt = self.risk.contract_levels(fresh, ctx.price, plan, now)
        if opt is None:
            logger.info("Entry for %s dropped: no contract price levels (no IV and no delta)", ctx.symbol)
            return False
        plan["entry_max"] = opt["entry_max"]
        sign = 1 if setup.direction == "CALL" else -1
        if sign * (ctx.price - plan["target1"]) >= 0 or opt["opt_target1"] <= opt["opt_entry"] or \
                opt["opt_stop"] >= opt["opt_entry"]:
            # the move already happened before the alert (price at or past target 1), so the contract
            # targets would sit at or below the entry price
            logger.info("Entry for %s dropped: price %.2f at or past target 1 %.2f, or contract stop %.2f and "
                        "target 1 %.2f not around the entry %.2f", ctx.symbol, ctx.price, plan["target1"],
                        opt["opt_stop"], opt["opt_target1"], opt["opt_entry"])
            return False
        premium_stop_pct = self.selector.tier_rules.premium_stops[tier] if tier else None
        expiry_bucket = bucket_for_dte(int(contract.get("dte", -1)))
        signal_id = "%s_%s_%s_%s" % (
            ctx.symbol, setup.direction, expiry_bucket or trade_type, now.strftime("%Y%m%d%H%M")
        )
        signal_route_audit = build_route_audit(
            self.v27_router,
            ctx.biases,
            setup.direction,
            "early_5m" if setup.setup_tf.lower() == "5m" else "confirmed_15m",
            score=score.total,
            regime=regime.label,
            now=now,
            engine=setup.engine,
        )
        quote_time = fresh["quote_ts"].strftime("%H:%M:%S") if fresh["quote_ts"] else now.strftime("%H:%M:%S")
        sig_meta = {"date_iso": now.date().isoformat(), "trigger_tf": self.trigger_tf,
                    "bias": dres.axes.get("trend", (0, ""))[0], "stop_tf": self.signals.stop_tf_for(trade_type)}
        values = self.fmt.entry_values(sig_meta, ctx, setup, fresh, plan, score, flow, regime, iv_rank, trade_type,
                                       quote_time, opt)
        values["tier"] = tier or "n/a"
        values["premium_stop_pct"] = "%.0f" % (premium_stop_pct * 100.0) if premium_stop_pct else "n/a"
        values["entry"] = fmt_price(opt["opt_entry"])
        # "Don't chase" (Phase 2, decision B). alert_caption.txt appends {late_note_en} / {late_note_ar} to the
        # Entry line, so BOTH keys must always be set: Formatter's _Safe renders a missing key as the literal
        # "n/a", which would put "Entry: $2.50 n/a" in front of subscribers. Empty string when the alert is on
        # time or the action is not `mark`; the label itself lives in templates/labels.json.
        note = self.fmt.labels.get("late_note", {})
        marking = self.late_action == "mark" and late[0]
        values.update({"late_note_en": note.get("en", "") if marking else "",
                       "late_note_ar": note.get("ar", "") if marking else "",
                       "late": "1" if late[0] else "", "late_pct": "%.2f" % late[1],
                       "late_atr": "%.2f" % late[2]})
        # The contract menu (2.7). Both keys are always set, empty when the menu is off or every cell was
        # dropped by the gates: the renderer turns a MISSING key into the literal "n/a".
        cells = []
        try:
            cells = self.menu.build(chain or {}, setup.direction, trade_type, ctx.price, now)
        except Exception:  # an informational block must never stop an alert
            logger.exception("Contract menu failed for %s", ctx.symbol)
        values["menu_en"] = self.menu.render(cells, self.fmt.labels, "en")
        values["menu_ar"] = self.menu.render(cells, self.fmt.labels, "ar")
        expiry = datetime.strptime(contract["expiration"], "%Y%m%d").date()
        card = self.card.render(setup.direction, values["symbol_strike"],
                                "%s%s" % (expiry.isoformat(), " 0DTE" if contract["dte"] == 0 else ""),
                                fmt_price(opt["opt_entry"]))
        caption = self.fmt.render("alert_caption", values)
        channel = self._channel_for(ctx, setup)
        message_id = await self.tg.send(channel, "entry", caption, signal_id=signal_id, photo=card)
        if message_id is None:
            return False
        if self.send_details:
            await self.tg.send(channel, "details", self.fmt.render("alert_details", values), signal_id=signal_id,
                               reply_to=message_id)
        self.store.execute(
            "INSERT OR REPLACE INTO signals (id, created_ts, symbol, direction, engine, setup_tf, grade, score, kind, "
            "trade_type, contract_key, root, expiration, strike, opt_right, level, trigger_level, invalidation, "
            "target1, target2, entry_max, valid_until, time_stop_bars, state, channel, chat_id, message_id, "
            "underlying_at_alert, option_mid_at_alert, opt_entry, opt_stop, opt_target1, opt_target2, payload, "
            "tier, premium_stop_pct, expiry_bucket) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, 'ENTRY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SENT', ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?)",
            (signal_id, int(time.time()), ctx.symbol, setup.direction, setup.engine, setup.setup_tf, score.grade,
             score.total, trade_type, contract["key"], root, contract["expiration"], contract["strike"],
             contract["right"], setup.level, plan["trigger"], plan["invalidation"], plan["target1"], plan["target2"],
             plan["entry_max"], int(plan["valid_until"].timestamp()), plan["time_stop_bars"], channel,
             self.tg.chats.get(channel), message_id, ctx.price, mid(fresh), opt["opt_entry"], opt["opt_stop"],
             opt["opt_target1"], opt["opt_target2"],
             json.dumps({"axes": {k: [round(v[0], 1), v[1]] for k, v in score.axes.items()},
                         "penalties": score.penalties, "detections": [d.fid for d in setup.entries],
                         "biases": signal_route_audit["biases"],
                         "routes": signal_route_audit["routes"],
                         "tier": tier, "premium_stop_pct": premium_stop_pct,
                         "ctg": final_ctg.to_dict() if self.v27_routing_enabled else None}),
             tier, premium_stop_pct, expiry_bucket))
        self.store.log_state(signal_id, "CONFIRMED", "SENT", "entry alert sent")
        self.store.add_signal_event(signal_id, "SIGNAL_SENT", {
            "symbol": ctx.symbol,
            "expiry_bucket": expiry_bucket,
            "tier": tier,
            "premium_stop_pct": premium_stop_pct,
            "canonical_ticker": ticker_valid,
        })
        logger.info("ENTRY ALERT %s %s %s grade %s score %.0f", ctx.symbol, setup.direction, describe(fresh),
                    score.grade, score.total)
        return True
