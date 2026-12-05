"""Per-strategy kill switch. WARN by default after the 9 November 2026 misfire.

What happened, because it decides the whole design of this file. The first version swept at 16:30 on
9 November, read the last 30 CLOSED trades of every filter out of bot.db - which at that point held only
October's history, none of it with a recorded exit bid - and disabled 21 strategies in one pass, including
two whose mean was POSITIVE. Two defects:

  1. **It counted trades from before it existed.** The limits were meant to judge the deployed bot and were
     applied to a month of pre-deploy history, with 29 of 30 exits ESTIMATED from the mid.
  2. **Its drawdown was not a drawdown.** It summed per-trade percentage returns, so 30 trades averaging
     -20% produced a "drawdown" of 600% against a 60% limit. Every filter with enough history was certain to
     breach on the first sweep; the limit could not have been respected by any strategy.

The four changes:

  * **mode.** `warn` (the default) messages the server channel and changes NOTHING - no disabling, no
    database marker, no config write. `disable` is the old behaviour and stays available, deliberately
    behind a setting that has to be turned on.
  * **since.** Only trades closed at or after `[strategy_guard] since` count, default the deploy time. A
    strategy cannot be judged on behaviour that predates the code being judged.
  * **measured exits only.** A trade with no recorded `last_opt_bid` is SKIPPED, not estimated. The mid
    flatters a long option by about half a spread, and an estimate has no business inside a rule that can
    switch a strategy off.
  * **a real drawdown.** The peak-to-trough fall of an equity curve in which each trade stakes
    `capital_fraction_per_trade` of the account: E_k = E_{k-1} x (1 + f x r_k), with each r_k floored at
    -100% because a long option cannot lose more than its premium. It is a percentage of capital, bounded
    by 100%, and `max_drawdown_pct` is compared against THAT. The old number was unbounded and dimensionless.

In `warn` mode this file also UNDOES the misfire, which is the honest meaning of the mode: any
`strategy_disabled_` row left in the database is cleared rather than re-applied, and any
`enabled = false  # auto-disabled ...` line the guard wrote into bot.cfg is restored to `true`. Both are
logged with the filter ids, so the recovery is visible rather than silent.
"""

import logging
import os
import re
import time
from datetime import datetime, timezone

logger = logging.getLogger("strategy_guard")

KV_PREFIX = "strategy_disabled_"
AUTO_MARK = "auto-disabled"
MODES = ("warn", "disable")


def parse_since(text):
    """An ISO stamp from config -> a unix timestamp. 0 (no floor) when it cannot be read."""
    raw = (text or "").strip().replace("Z", "+00:00")
    if not raw:
        return 0.0
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M%z", "%Y-%m-%d"):
        try:
            when = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp()
    logger.error("[strategy_guard] since=%r could not be read; no floor is applied", text)
    return 0.0


class StrategyGuard:
    def __init__(self, cfg, store, filters, telegram, cfg_path=None):
        self.store = store
        self.filters = filters
        self.tg = telegram
        self.enabled = cfg.bool("strategy_guard", "enabled")
        self.mode = cfg.str("strategy_guard", "mode").strip().lower()
        if self.mode not in MODES:
            raise ValueError("[strategy_guard] mode must be one of %s, got %r" % (", ".join(MODES), self.mode))
        self.window = cfg.int("strategy_guard", "window")
        self.min_trades = cfg.int("strategy_guard", "min_trades")
        self.max_dd = cfg.float("strategy_guard", "max_drawdown_pct")
        self.min_mean = cfg.float("strategy_guard", "min_mean_pct")
        self.stake = cfg.float("strategy_guard", "capital_fraction_per_trade")
        self.since = parse_since(cfg.str("strategy_guard", "since"))
        self.persist = cfg.bool("strategy_guard", "persist_to_cfg")
        self.channel = cfg.str("strategy_guard", "channel")
        self.cfg_path = cfg_path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                 "config", "bot.cfg")
        logger.info("Strategy guard: mode=%s, since=%s, window=%d, stake=%.2f, limits mean %.1f%% / "
                    "drawdown %.1f%%", self.mode,
                    datetime.fromtimestamp(self.since, timezone.utc).isoformat() if self.since else "no floor",
                    self.window, self.stake, self.min_mean, self.max_dd)
        if self.mode == "warn":
            self.recover()
        else:
            self._reapply()

    # ----------------------------------------------------------------------------------- recovery
    def recorded_disables(self):
        """The filter ids the guard has recorded as disabled, from its OWN table - not guessed."""
        rows = self.store.query("SELECT key FROM kv WHERE key LIKE ?", (KV_PREFIX + "%",))
        out = []
        for r in rows:
            tail = str(r["key"])[len(KV_PREFIX):]
            try:
                out.append(int(tail))
            except ValueError:
                continue
        return sorted(out)

    def recover(self):
        """Undo the misfire: clear every recorded disable and repair bot.cfg. Returns the ids cleared."""
        fids = self.recorded_disables()
        for fid in fids:
            self.store.kv_set("%s%d" % (KV_PREFIX, fid), None)
            if fid not in self.filters.enabled:
                self.filters.enabled.append(fid)
        if fids:
            self.filters.enabled.sort()
            logger.warning("Strategy guard RECOVERY: cleared %d recorded disables and re-enabled %s",
                           len(fids), ", ".join(str(f) for f in fids))
        repaired = self.unmark_cfg()
        if repaired:
            logger.warning("Strategy guard RECOVERY: restored enabled = true in bot.cfg for %s",
                           ", ".join("filter.%02d" % f for f in repaired))
        return fids, repaired

    def unmark_cfg(self):
        """Restore every `enabled = false  # auto-disabled ...` line the guard wrote. Returns the fids."""
        try:
            with open(self.cfg_path, encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError as exc:
            logger.error("Strategy guard could not read %s: %s", self.cfg_path, exc)
            return []
        section, fixed = None, []
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("["):
                section = stripped.strip("[]")
                continue
            if AUTO_MARK not in line or not re.match(r"^\s*enabled\s*=", line):
                continue
            lines[i] = "enabled = true\n"
            if section and section.startswith("filter."):
                try:
                    fixed.append(int(section.split(".", 1)[1]))
                except ValueError:
                    pass
        if not fixed and AUTO_MARK not in "".join(lines):
            return []
        if not fixed:
            return []
        try:
            with open(self.cfg_path, "w", encoding="utf-8") as fh:
                fh.writelines(lines)
        except OSError as exc:
            logger.error("Strategy guard could not write %s: %s", self.cfg_path, exc)
            return []
        return sorted(fixed)

    def _reapply(self):
        """disable mode only: honour disables recorded earlier, so a restart cannot resurrect one."""
        for fid in list(self.filters.enabled):
            if self.store.kv_get("%s%d" % (KV_PREFIX, fid), None):
                self.filters.enabled.remove(fid)
                logger.warning("Strategy %d stays disabled (recorded breach)", fid)

    def _remember(self, fid, reason):
        self.store.kv_set("%s%d" % (KV_PREFIX, fid), "%d|%s" % (int(time.time()), reason))

    def _write_cfg(self, fid):
        """Set `enabled = false` in this filter's section, touching that one line and no other."""
        section = "[filter.%02d]" % fid
        try:
            with open(self.cfg_path, encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError as exc:
            logger.error("Strategy guard could not read %s: %s", self.cfg_path, exc)
            return False
        inside, done = False, False
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("["):
                if inside:
                    break
                inside = stripped == section
                continue
            if inside and re.match(r"^\s*enabled\s*=", line):
                lines[i] = "enabled = false  # %s %s by the strategy guard\n" % (AUTO_MARK, stamp)
                done = True
                break
        if not done:
            logger.error("Strategy guard found no `enabled` line in %s", section)
            return False
        try:
            with open(self.cfg_path, "w", encoding="utf-8") as fh:
                fh.writelines(lines)
        except OSError as exc:
            logger.error("Strategy guard could not write %s: %s", self.cfg_path, exc)
            return False
        return True

    # ----------------------------------------------------------------------------------- the metrics
    @staticmethod
    def exit_value(row):
        """The recorded exit BID, or None. There is no estimate: a guess cannot switch a strategy off."""
        bid = row.get("last_opt_bid")
        try:
            bid = float(bid) if bid is not None else None
        except (TypeError, ValueError):
            return None
        return bid if (bid is not None and bid > 0) else None

    def trades_for(self, fid, with_meta=False):
        """Returns per trade on capital at risk, for trades closed at or after `since` with a real bid."""
        rows = self.store.query(
            "SELECT payload, opt_entry, last_opt_bid, closed_ts FROM signals WHERE kind='ENTRY' AND "
            "state='CLOSED' AND opt_entry IS NOT NULL AND payload IS NOT NULL AND closed_ts >= ? "
            "ORDER BY closed_ts", (int(self.since),))
        out, skipped = [], 0
        for r in rows:
            try:
                import json
                fids = (json.loads(r["payload"]) or {}).get("detections") or []
            except (TypeError, ValueError):
                continue
            if fid not in fids:
                continue
            entry = float(r["opt_entry"]) if r["opt_entry"] is not None else 0.0
            if entry <= 0:
                continue
            exit_px = self.exit_value(r)
            if exit_px is None:
                skipped += 1
                continue
            # floored at -100%: a long option cannot lose more than the premium paid
            out.append(max(-100.0, (exit_px - entry) / entry * 100.0))
        if self.window:
            out = out[-self.window:]
        return (out, {"skipped_no_bid": skipped}) if with_meta else out

    def drawdown(self, nets):
        """Peak-to-trough fall, in percent of capital, of an equal-stake equity curve.

        Each trade stakes `capital_fraction_per_trade` of the account and returns `r` on that stake, so the
        account multiplies by (1 + f*r). The result is a real drawdown: bounded by 100%, comparable with
        `max_drawdown_pct`, and it does not grow simply because there are more trades - which is exactly what
        the old running-sum version did.
        """
        equity, peak, worst = 1.0, 1.0, 0.0
        f = max(0.0, min(1.0, self.stake))
        for v in nets:
            equity *= (1.0 + f * (max(-100.0, v) / 100.0))
            equity = max(0.0, equity)
            peak = max(peak, equity)
            if peak > 0:
                worst = min(worst, (equity - peak) / peak)
        return -worst * 100.0

    def check(self, fid):
        """(breached, reason, stats) for one filter, without acting on it."""
        nets, meta = self.trades_for(fid, with_meta=True)
        stats = {"n": len(nets), "mean": None, "drawdown": None,
                 "skipped_no_bid": meta["skipped_no_bid"]}
        if len(nets) < self.min_trades:
            return False, ("only %d measured trades since the floor (need %d; %d more had no recorded exit "
                           "bid)" % (len(nets), self.min_trades, meta["skipped_no_bid"])), stats
        mean = sum(nets) / len(nets)
        dd = self.drawdown(nets)
        stats["mean"], stats["drawdown"] = mean, dd
        if dd > self.max_dd:
            return True, ("drawdown %.1f%% of capital over %d trades is past the %.1f%% limit"
                          % (dd, len(nets), self.max_dd)), stats
        if mean < self.min_mean:
            return True, ("mean %.2f%% per trade over %d trades is below the %.2f%% limit"
                          % (mean, len(nets), self.min_mean)), stats
        return False, "within limits (mean %.2f%%, drawdown %.1f%%)" % (mean, dd), stats

    # ------------------------------------------------------------------------------------- the sweep
    async def sweep(self):
        """Check every enabled filter. Returns the fids that breached (disabled only in `disable` mode)."""
        if not self.enabled:
            return []
        breached = []
        for fid in list(self.filters.enabled):
            try:
                hit, reason, stats = self.check(fid)
            except Exception:  # one unreadable strategy must not stop the sweep
                logger.exception("Strategy guard failed on filter %d", fid)
                continue
            if not hit:
                continue
            breached.append(fid)
            if self.mode == "warn":
                logger.warning("Strategy %d WOULD BE DISABLED (warn mode): %s", fid, reason)
                text = ("\u26a0\ufe0f Strategy %d would be disabled\n%s\nTrades counted: %d (exits measured "
                        "at the bid; %d skipped for having none), mean %.2f%%, drawdown %.1f%% of capital.\n"
                        "WARN MODE: nothing was disabled and no config was changed."
                        % (fid, reason, stats["n"], stats["skipped_no_bid"], stats["mean"] or 0.0,
                           stats["drawdown"] or 0.0))
            else:
                if fid in self.filters.enabled:
                    self.filters.enabled.remove(fid)
                self._remember(fid, reason)
                wrote = self._write_cfg(fid) if self.persist else False
                logger.error("Strategy %d DISABLED: %s", fid, reason)
                text = ("\u26d4 Strategy %d disabled\n%s\nTrades counted: %d (exits measured at the bid; %d "
                        "skipped for having none), mean %.2f%%, drawdown %.1f%% of capital.\nConfig %s."
                        % (fid, reason, stats["n"], stats["skipped_no_bid"], stats["mean"] or 0.0,
                           stats["drawdown"] or 0.0,
                           "updated" if wrote else "NOT updated - set enabled = false by hand"))
            try:
                await self.tg.send(self.channel, "strategy_%s" % self.mode, text)
            except Exception:
                logger.exception("Strategy guard could not send the notice for filter %d", fid)
        return breached
