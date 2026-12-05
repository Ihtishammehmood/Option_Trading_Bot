"""Wall Street Options alert bot: main entry point.

Run from the bot folder:  python run_bot.py
The bot reads market data only. It never places, changes or cancels orders (see core/ib_data.py).
"""

import argparse
import asyncio
import logging
import signal
import sys
import time

from core.bars import BarStore
from core.ib_data import IBData
from core.market_calendar import CLOCK, MarketCalendar
from core.store import Store
from core.theta_client import ThetaClient
from core.theta_terminal import ThetaTerminal
from core.universe import Universe
from ops.health import KillSwitch, ResourceMonitor
from settings import Config, setup_logging
from signals.pipeline import Pipeline

logger = setup_logging("bot")


class Bot:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.args = args
        self.run_mode = cfg.str("general", "run_mode")
        if self.run_mode not in ("dry_run", "live_send"):
            raise ValueError("[general] run_mode must be dry_run or live_send")
        self.deadline_s = cfg.float("general", "cycle_deadline_s")
        self.poll_s = cfg.float("general", "cycle_poll_s")
        self.idle_heartbeat_min = cfg.float("general", "idle_heartbeat_min")
        self.max_und_age = cfg.float("gates", "max_underlying_age_s")
        self.health_interval = cfg.float("health", "interval_s")
        self.universe = Universe(cfg)
        self.calendar = MarketCalendar()
        self.store = Store()
        self.theta = ThetaClient(cfg)
        self.terminal = ThetaTerminal(cfg, self.theta)
        self.ib = IBData(cfg, self.universe, self.store, self.calendar)
        self.bars = BarStore(self.calendar, self.universe, self.store, cfg)
        self.monitor = ResourceMonitor(cfg)
        self.kill = KillSwitch(cfg)
        self.stop_event = asyncio.Event()
        self.cycle_times = []
        self.last_cycle_minute = None
        self.theta_ready = False
        self._theta_probe_fails = 0
        self._last_theta_check = 0.0
        self._kill_state = None
        self._no_live_notified = set()
        self._resub_task = None
        self.pipeline = Pipeline(self)

    # ------------------------------------------------------------------------------------------------ startup
    async def start(self):
        logger.info("Run mode: %s. Watchlist: %d alerting symbols plus context %s", self.run_mode,
                    len(self.universe.alert_symbols()),
                    ", ".join(s.symbol for s in self.universe.all() if not s.alerts))
        self.theta_ready = await self.terminal.ensure_running()
        if not self.theta_ready:
            logger.error("Theta Terminal not ready yet: options alerts are blocked by the kill switch until it answers")
        await self.ib.connect()
        await self.ib.qualify()
        await self.ib.backfill_all()
        self.bars.load_history()
        self.ib.on_new_bar = self.bars.on_new_bar
        self.ib.on_forming_bar = self.bars.on_forming_bar
        await self.ib.subscribe_live()
        await self.pipeline.startup()

    # ------------------------------------------------------------------------------------------------ main loop
    async def run(self):
        await self.start()
        last_health = 0.0
        last_idle_log = 0.0
        while not self.stop_event.is_set():
            now = CLOCK.now()
            if not self.calendar.is_open(now):
                if time.time() - last_idle_log > self.idle_heartbeat_min * 60:
                    logger.info("Market closed (%s). Waiting.", now.strftime("%Y-%m-%d %H:%M:%S ET"))
                    last_idle_log = time.time()
                try:
                    await self.pipeline.idle_tasks(now)
                except Exception:  # an idle task must never stop the bot
                    logger.exception("Idle task failed")
                if time.time() - last_health > self.health_interval:
                    last_health = time.time()
                    self.monitor.sample()
                await self._sleep(5)
                continue
            await self.ib.ensure_connected()
            try:
                await self.pipeline.ensure_history(now)
            except Exception:  # the history check must never stop the session
                logger.exception("History check failed")
            minute = now.replace(second=0, microsecond=0)
            if minute != self.last_cycle_minute and now.second >= 1:
                await self._wait_for_bars(minute)
                self.last_cycle_minute = minute
                try:
                    await self._cycle(minute)
                except Exception:  # one bad cycle must never stop the bot during the session
                    logger.exception("Cycle %s failed", minute.strftime("%H:%M"))
            if time.time() - last_health > self.health_interval:
                last_health = time.time()
                # in the background, so a slow IBKR answer never delays the minute cycle
                if self._resub_task is None or self._resub_task.done():
                    self._resub_task = asyncio.create_task(self.ib.resubscribe_stalled())
                await self._check_theta()
            await self._sleep(self.poll_s)
        await self.shutdown()

    async def _check_theta(self):
        ready = await self.theta.ready()
        # one slow probe while the Terminal is busy is not an outage (it tripped the kill switch for 5 minutes on
        # Oct 1 with nothing in the Terminal log), so two failed probes in a row mark it not ready
        if not ready and self.theta_ready:
            self._theta_probe_fails += 1
            if self._theta_probe_fails < 2:
                return
        self._theta_probe_fails = 0
        if ready != self.theta_ready:
            logger.warning("Theta Terminal is now %s", "ready" if ready else "NOT ready")
            self.theta_ready = ready
            if ready:
                self.pipeline.start_backfills()
        self.theta_ready = ready

    async def _wait_for_bars(self, minute):
        """Wait until the 1-minute bar that closed at `minute` has arrived for every symbol, or the deadline."""
        target = minute.timestamp() - 60
        t0 = time.time()
        while time.time() - t0 < self.deadline_s + 1:
            waiting = [s for s in self.ib.contracts if (self.bars.last_closed_min.get(s) or 0) < target]
            if not waiting:
                return []
            if (CLOCK.now() - minute).total_seconds() >= self.deadline_s:
                return waiting
            await asyncio.sleep(self.poll_s)
        return [s for s in self.ib.contracts if (self.bars.last_closed_min.get(s) or 0) < target]

    async def _cycle(self, minute):
        t0 = time.perf_counter()
        self.bars.invalidate_cache()
        target = minute.timestamp() - 60
        late = [s for s in self.ib.contracts if (self.bars.last_closed_min.get(s) or 0) < target]
        ages = {s: self.ib.tick_age_s(s) for s in self.ib.contracts}
        delayed = set(self.ib.delayed_symbols())
        stale = [s for s, age in ages.items() if age is None or age > self.max_und_age or s in delayed]
        if delayed:
            self.ib.kill_reasons["delayed"] = "delayed (not live) data on %s" % ", ".join(sorted(delayed))
        else:
            self.ib.kill_reasons.pop("delayed", None)
        known = [a for a in ages.values() if a is not None]
        if len(set(late) | set(stale)) <= self.kill.max_stale_fraction * len(ages):
            for code in (10197, 10167):
                self.ib.kill_reasons.pop(code, None)
        no_live = dict(self.ib.no_live)
        if len(no_live) > self.kill.max_stale_fraction * len(ages):
            self.ib.kill_reasons["no_live"] = "no live data on %s" % ", ".join(sorted(no_live))
        else:
            self.ib.kill_reasons.pop("no_live", None)
        if set(no_live) != self._no_live_notified:
            self._no_live_notified = set(no_live)
            if no_live:
                await self.pipeline.tg.admin("No live IBKR data, skipped until fixed: %s" % ", ".join(
                    "%s (%s)" % item for item in sorted(no_live.items())))
        theta_streak = self.theta.fail_streak if self.theta_ready else 999
        kill_on, reasons = self.kill.evaluate(len(stale), len(ages), theta_streak, self.ib.is_connected(),
                                              self.ib.kill_reasons, self.pipeline.last_spread_state)
        if kill_on != self._kill_state:
            self._kill_state = kill_on
            await self.pipeline.tg.admin("Kill switch %s: %s" % ("ON" if kill_on else "off", "; ".join(reasons) or
                                                               "all checks healthy"))
        result = await self.pipeline.run_cycle(minute, stale=set(stale), late=set(late), kill_on=kill_on,
                                               kill_reasons=reasons)
        elapsed = time.perf_counter() - t0
        self.cycle_times.append(elapsed)
        usage = self.monitor.sample()
        self.store.add_health((int(time.time()), elapsed, len(stale), _mb(usage["bot"]), _cpu(usage["bot"]),
                               _mb(usage["java"]), _cpu(usage["java"]), _mb(usage["tws"]), _cpu(usage["tws"]),
                               1 if kill_on else 0, "; ".join(reasons)[:500]))
        logger.info("Cycle %s done in %.2f s | bars late %d %s | ticks stale %d (max age %.1f s) | kill %s | RSS bot "
                    "%.0f MB, Terminal %.0f MB, TWS %.0f MB | %s",
                    minute.strftime("%H:%M"), elapsed, len(late), ",".join(late[:6]), len(stale),
                    max(known) if known else -1, "ON" if kill_on else "off", _mb(usage["bot"]) or 0,
                    _mb(usage["java"]) or 0, _mb(usage["tws"]) or 0, result.get("summary", ""))

    async def _sleep(self, seconds):
        try:
            await asyncio.wait_for(self.stop_event.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def shutdown(self):
        logger.info("Shutting down")
        logger.info(self.monitor.summary())
        if self.cycle_times:
            ordered = sorted(self.cycle_times)
            logger.info("Cycle time over %d cycles: p50 %.2f s, p95 %.2f s, max %.2f s", len(ordered),
                        ordered[len(ordered) // 2], ordered[int(len(ordered) * 0.95) - 1 if len(ordered) > 1 else 0],
                        ordered[-1])
        await self.pipeline.shutdown()
        self.ib.disconnect()
        await self.theta.close()
        self.terminal.stop()
        self.store.close()


def _mb(usage):
    return round(usage[0], 1) if usage and usage[0] is not None else None


def _cpu(usage):
    return round(usage[1], 1) if usage and usage[1] is not None else None


def main():
    parser = argparse.ArgumentParser(description="Wall Street Options alert bot")
    parser.add_argument("--minutes", type=float, default=0, help="stop after this many minutes (0 = run until stopped)")
    args = parser.parse_args()
    cfg = Config()
    bot = Bot(cfg, args)

    async def runner():
        loop = asyncio.get_running_loop()
        if args.minutes > 0:
            loop.call_later(args.minutes * 60, bot.stop_event.set)
        try:
            loop.add_signal_handler(signal.SIGINT, bot.stop_event.set)
        except NotImplementedError:
            pass
        await bot.run()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        logger.info("Stopped by keyboard interrupt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
