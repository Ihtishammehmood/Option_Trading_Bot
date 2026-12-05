"""Result recording: the daily summary for the general channel and the weekly performance report by engine, grade and
direction (CSV in the reports folder plus a text message to the admin), used to tune thresholds from real results.

Also the daily and weekly result reports for the channels (Bader, Oct 11): images with the trades the bot closed
and their result in dollars for one contract. A trade is an entry alert that triggered. Its result is the contract
price when the bot closed it (target 2, stop or time stop) against the entry price of the alert: above the entry
is a win, anything else a loss. Trades still open are listed with their latest price and are not counted until
they close. While the bot posts live, only the trades whose entry alert was posted in a channel are in the reports:
an alert that went to the outbox folder in a dry run was never seen by the subscribers. [reports] count_from sets
the moment the reports start from: alerts created before it are left out (the test sessions before the launch)."""

import csv
import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta

from alerts.formatter import fmt_strike
from core.market_calendar import CLOCK
from settings import ET, REPORTS_DIR, ConfigError
from signals.state import LEGACY_OUTCOMES, NOT_TRIGGERED

logger = logging.getLogger("recorder")

# NOT_TRIGGERED ("never became a trade") against EXPIRY ("became a trade and was held to expiry"). The former
# was called EXPIRED until 2026-11-07, two letters from the latter and meaning the opposite, so every report
# below counts both spellings and rows written before the rename keep counting (Phase 1 defect 4).
OUTCOME_KEYS = ("TARGET", "INVALIDATED", "INVALIDATED_AFTER_T1", "INVALIDATED_BEFORE_TRIGGER", "TIMEOUT",
                NOT_TRIGGERED, "EXPIRED", "EXPIRY", "T1_THEN_EXPIRY")
NOT_TRIGGERED_ANY = (NOT_TRIGGERED,) + tuple(LEGACY_OUTCOMES)


class Recorder:
    def __init__(self, cfg, store, telegram, formatter, card):
        self.store = store
        self.tg = telegram
        self.fmt = formatter
        self.card = card
        self.report_labels = formatter.labels["report"]
        # 1 while posting live: the reports then keep only the trades whose entry alert went out to a channel
        self.posted_only = 0 if telegram.dry_run else 1
        count_from = cfg.str("reports", "count_from")
        try:
            self.count_from = int(datetime.strptime(count_from, "%Y-%m-%d %H:%M").replace(tzinfo=ET).timestamp()) \
                if count_from else 0
        except ValueError:
            raise ConfigError("[reports] count_from must be empty or YYYY-MM-DD HH:MM, got '%s'" % count_from)
        self.daily_report_on = cfg.bool("reports", "daily_report")
        self.daily_report_time = cfg.str("reports", "daily_report_time")
        self.weekly_image_on = cfg.bool("reports", "weekly_image_report")
        self.report_channels = cfg.list("reports", "report_channels")
        self.post_empty = cfg.bool("reports", "post_empty_reports")
        self.multiplier = cfg.float("reports", "contract_multiplier")
        self.daily_width = cfg.int("reports", "daily_image_width")
        self.weekly_width = cfg.int("reports", "weekly_image_width")
        self.bot_name = cfg.str("general", "bot_name")
        self.summary_enabled = cfg.bool("telegram", "daily_summary")
        self.summary_time = cfg.str("telegram", "daily_summary_time")
        self.weekly_day = cfg.str("reports", "weekly_day").upper()[:3]
        self.weekly_time = cfg.str("reports", "weekly_time")

    def _signals_since(self, since_ts):
        return self.store.query("SELECT * FROM signals WHERE kind='ENTRY' AND created_ts>=? ORDER BY created_ts",
                                (int(since_ts),))

    async def daily_summary(self, day):
        start = datetime(day.year, day.month, day.day, tzinfo=ET).timestamp()
        rows = [r for r in self._signals_since(start) if r["created_ts"] < start + 86400]
        count = lambda outcome: sum(1 for r in rows if r["outcome"] == outcome)
        lines = []
        for r in rows:
            lines.append("%s %s %s | %s | %s" % (r["symbol"], r["direction"], r["grade"], r["state"],
                                                 r["outcome"] or "open"))
        values = {"bot_name": self.bot_name, "date_iso": day.isoformat(), "alerts": len(rows),
                  "triggered": sum(1 for r in rows if r["triggered_ts"]), "t1": sum(1 for r in rows if r["t1_ts"]),
                  "t2": count("TARGET"), "invalidated": count("INVALIDATED") + count("INVALIDATED_AFTER_T1") +
                  count("INVALIDATED_BEFORE_TRIGGER"), "not_triggered": sum(count(o) for o in NOT_TRIGGERED_ANY),
                  "expired": sum(count(o) for o in NOT_TRIGGERED_ANY),   # old template key, same number
                  "timeout": count("TIMEOUT"),
                  "lines": "\n".join(lines) if lines else "-"}
        text = self.fmt.render("daily_summary", values)
        if self.summary_enabled:
            await self.tg.send("general", "daily_summary", text)
        logger.info("Daily summary %s: %d alerts", day, len(rows))

    def weekly_report(self):
        since = time.time() - 7 * 86400
        rows = self._signals_since(since)
        groups = defaultdict(list)
        for r in rows:
            for key in (("engine", r["engine"]), ("grade", r["grade"]), ("direction", r["direction"])):
                groups[key].append(r)
        stamp = CLOCK.now().strftime("%Y%m%d")
        path = os.path.join(REPORTS_DIR, "weekly_report_%s.csv" % stamp)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["group", "value", "alerts", "triggered", "target1", "target2", "invalidated", "timeout",
                             "expired", "avg_mfe_und_pct", "avg_mae_und_pct", "avg_mfe_opt_pct", "avg_mae_opt_pct"])
            lines = []
            for (group, value), items in sorted(groups.items()):
                trig = sum(1 for r in items if r["triggered_ts"])
                t1 = sum(1 for r in items if r["t1_ts"])
                t2 = sum(1 for r in items if r["outcome"] == "TARGET")
                inv = sum(1 for r in items if (r["outcome"] or "").startswith("INVALIDATED"))
                tout = sum(1 for r in items if r["outcome"] == "TIMEOUT")
                exp = sum(1 for r in items if r["outcome"] in NOT_TRIGGERED_ANY)
                avg = lambda key: (sum(r[key] for r in items if r[key] is not None) /
                                   max(1, sum(1 for r in items if r[key] is not None)))
                writer.writerow([group, value, len(items), trig, t1, t2, inv, tout, exp, round(avg("mfe_und"), 2),
                                 round(avg("mae_und"), 2), round(avg("mfe_opt"), 2), round(avg("mae_opt"), 2)])
                lines.append("%s %s: %d alerts, %d triggered, T1 %d, T2 %d, invalidated %d" % (
                    group, value, len(items), trig, t1, t2, inv))
        logger.info("Weekly report written: %s (%d signals)", path, len(rows))
        return path, lines

    # ------------------------------------------------------------------------------- result reports for the channels
    @staticmethod
    def _money(value, signed=False):
        text = "${:,.0f}".format(abs(value))
        if value < 0:
            return "-" + text
        return ("+" + text) if signed and value > 0 else text

    @staticmethod
    def _day_bounds(day):
        start = datetime(day.year, day.month, day.day, tzinfo=ET)
        return start.timestamp(), (start + timedelta(days=1)).timestamp()

    def _trade(self, sig):
        """One report row for a triggered signal: the contract, its entry price and its exit (or latest) price,
        and the result in dollars for one contract. None when the signal has no contract prices."""
        entry = sig.get("opt_entry") or sig.get("option_mid_at_alert")
        price = sig.get("last_opt_mid")
        if not entry or not price:
            return None
        pnl = int(round((price - entry) * self.multiplier))
        status = "OPEN" if sig["state"] != "CLOSED" else ("WIN" if pnl > 0 else "LOSS")
        return {"title": "%s %s %s" % (sig["symbol"], fmt_strike(sig["strike"]), sig["direction"]),
                "prices": "$%.2f %s $%.2f" % (entry, self.report_labels["arrow"], price),
                "pnl": self._money(pnl, signed=True), "pnl_value": pnl, "status": status}

    # created at or after count_from, and the entry alert was posted in a channel (not written to the outbox folder)
    COUNTED = ("created_ts>=? AND (?=0 OR EXISTS (SELECT 1 FROM messages m WHERE m.signal_id=signals.id AND "
               "m.kind='entry' AND m.dry_run=0))")

    def _closed_trades(self, day):
        start, end = self._day_bounds(day)
        rows = self.store.query("SELECT * FROM signals WHERE kind='ENTRY' AND state='CLOSED' AND triggered_ts IS NOT "
                                "NULL AND closed_ts>=? AND closed_ts<? AND " + self.COUNTED + " ORDER BY closed_ts",
                                (int(start), int(end), self.count_from, self.posted_only))
        return [t for t in (self._trade(r) for r in rows) if t]

    def _open_trades(self):
        rows = self.store.query("SELECT * FROM signals WHERE kind='ENTRY' AND state='ACTIVE' AND " + self.COUNTED +
                                " ORDER BY triggered_ts", (self.count_from, self.posted_only))
        return [t for t in (self._trade(r) for r in rows) if t]

    def _totals(self, trades):
        wins = [t["pnl_value"] for t in trades if t["status"] == "WIN"]
        losses = [t["pnl_value"] for t in trades if t["status"] == "LOSS"]
        won, lost, count = sum(wins), sum(losses), len(wins) + len(losses)
        return {"wins": len(wins), "losses": len(losses), "count": count, "trades": "%d/%d" % (len(wins), count),
                "win_rate": ("%.0f%%" % (100.0 * len(wins) / count)) if count else "-", "won": self._money(won),
                "lost": self._money(lost), "net": self._money(won + lost, signed=True), "net_value": won + lost}

    async def _post(self, kind, text, png):
        """The same image and caption to every report channel. True when every send went out."""
        sent = [await self.tg.send(channel, kind, text, photo=png) for channel in self.report_channels]
        return all(message_id is not None for message_id in sent)

    async def daily_report(self, day):
        """The day's result image: the trades closed today, then the trades still open. True when nothing is left
        to send for the day."""
        if not self.daily_report_on:
            return True
        closed, still_open = self._closed_trades(day), self._open_trades()
        if not closed and not still_open and not self.post_empty:
            logger.info("Daily report %s: no trades, nothing posted", day)
            return True
        lab = self.report_labels
        totals = self._totals(closed)
        png = self.card.render_daily_report(self.daily_width, day.isoformat(), closed + still_open, totals)
        values = dict(totals, date_iso=day.isoformat(), date_ar=day.strftime("%d-%m-%Y"),
                      open_en=lab["open_caption_en"].format(n=len(still_open)) if still_open else "",
                      open_ar=lab["open_caption_ar"].format(n=len(still_open)) if still_open else "")
        sent = await self._post("daily_report", self.fmt.render("daily_report", values), png)
        logger.info("Daily report %s: %d closed (%d wins, %d losses, net %s), %d open, sent to all channels: %s",
                    day, totals["count"], totals["wins"], totals["losses"], totals["net"], len(still_open), sent)
        return sent

    async def weekly_image_report(self, days):
        """The week's result image, one row per session day (oldest first). True when nothing is left to send."""
        if not self.weekly_image_on or not days:
            return True
        lab = self.report_labels
        rows, week = [], []
        for day in days:
            trades = self._closed_trades(day)
            week.extend(trades)
            tot = self._totals(trades)
            word = lab["trade_word"] if tot["count"] == 1 else lab["trades_word"]
            stats = "%dW %s %dL %s %s" % (tot["wins"], lab["dot"], tot["losses"], lab["dot"], tot["win_rate"])
            rows.append({"name_en": lab["days_en"][day.weekday()], "name_ar": lab["days_ar"][day.weekday()],
                         "sub": "%s %d %s %d %s" % (day.strftime("%b"), day.day, lab["dot"], tot["count"], word),
                         "net": tot["net"], "net_value": tot["net_value"], "stats": stats if tot["count"] else "-"})
        if not week and not self.post_empty:
            logger.info("Weekly image report %s: no closed trades, nothing posted", days[-1])
            return True
        first, last = days[0], days[-1]
        months = lab["months_ar"]
        if first.month == last.month:
            range_en = "%s %d - %d, %d" % (first.strftime("%b"), first.day, last.day, last.year)
            range_ar = "%d - %d %s %d" % (first.day, last.day, months[last.month - 1], last.year)
        else:
            range_en = "%s %d - %s %d, %d" % (first.strftime("%b"), first.day, last.strftime("%b"), last.day,
                                              last.year)
            range_ar = "%d %s - %d %s %d" % (first.day, months[first.month - 1], last.day, months[last.month - 1],
                                             last.year)
        totals = self._totals(week)
        png = self.card.render_weekly_report(self.weekly_width, range_en, rows, totals)
        values = dict(totals, range_en=range_en, range_ar=range_ar)
        sent = await self._post("weekly_report", self.fmt.render("weekly_report", values), png)
        logger.info("Weekly image report %s: %d trades (%d wins, %d losses, net %s), sent to all channels: %s",
                    range_en, totals["count"], totals["wins"], totals["losses"], totals["net"], sent)
        return sent
