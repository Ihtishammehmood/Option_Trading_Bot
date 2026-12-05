"""Event calendar for the event-risk gate: earnings (per symbol), CPI and FOMC, read from config/events.csv, which
tools/update_events.py writes (manual rows always win)."""

import csv
import logging
import os
from datetime import datetime, time as dtime, timedelta

from settings import ET, EVENTS_FILE

logger = logging.getLogger("events")

FIELDS = ["type", "symbol", "date", "time_et", "timing", "status", "source", "fetched_at", "note"]


def read_events(path=EVENTS_FILE):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return [row for row in csv.DictReader(handle)]


def write_events(rows, path=EVENTS_FILE):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in FIELDS})
    os.replace(tmp, path)


class EventCalendar:
    def __init__(self, cfg, calendar):
        self.calendar = calendar
        self.buffer_confirmed = cfg.int("gates", "earnings_buffer_days_confirmed")
        self.buffer_estimated = cfg.int("gates", "earnings_buffer_days_estimated")
        self.before_min = cfg.float("gates", "macro_block_before_min")
        self.after_min = cfg.float("gates", "macro_block_after_min")
        self.macro_hold_types = set(cfg.list("gates", "macro_hold_block_types"))
        self.hold_days = {}
        for item in cfg.list("trade_types", "hold_days"):
            name, value = item.split(":")
            self.hold_days[name.strip()] = int(value)
        self.earnings = {}
        self.macro = []
        self.loaded_at = None
        self.reload()

    def reload(self):
        rows = read_events()
        earnings = {}
        macro = []
        for row in rows:
            try:
                day = datetime.strptime(row["date"], "%Y-%m-%d").date()
            except (KeyError, ValueError):
                continue
            kind = (row.get("type") or "").upper()
            if kind == "EARNINGS":
                earnings.setdefault((row.get("symbol") or "").upper(), []).append(
                    (day, (row.get("timing") or "unknown").lower(), (row.get("status") or "estimated").lower()))
            elif kind in ("CPI", "FOMC"):
                hhmm = row.get("time_et") or ("14:00" if kind == "FOMC" else "08:30")
                hour, minute = [int(x) for x in hhmm.split(":")[:2]]
                macro.append((kind, datetime.combine(day, dtime(hour, minute), tzinfo=ET)))
        self.earnings = earnings
        self.macro = sorted(macro, key=lambda item: item[1])
        self.loaded_at = datetime.now(ET)
        logger.info("Events loaded: earnings for %d symbols, %d CPI/FOMC events", len(earnings), len(macro))

    def next_earnings(self, symbol, today):
        future = [e for e in self.earnings.get(symbol, []) if e[0] >= today]
        return min(future) if future else None

    def blocking_reason(self, symbol, trade_type, now, expiry=None):
        """Reason text when the event gate blocks a long-premium alert, else None. The holding window is the trade
        type's holding period, cut at the contract's expiration date when that comes first (a contract cannot be
        held past its expiry)."""
        today = now.date()
        hold = self.hold_days.get(trade_type, 3)
        hold_end = self.calendar.add_trading_days(today, hold) if hold > 0 else today
        if expiry is not None and expiry < hold_end:
            hold_end = max(today, expiry)
        for day, timing, status in self.earnings.get(symbol, []):
            buffer_days = self.buffer_confirmed if status in ("confirmed", "manual") else self.buffer_estimated
            window_end = self.calendar.add_trading_days(hold_end, buffer_days)
            effective = day
            if timing in ("amc", "time-after-hours", "after"):
                effective = self.calendar.next_session_after(day) or day
            if today <= effective <= window_end and not (effective == today and timing in ("bmo", "time-pre-market")
                                                         and now.hour >= 10):
                return "earnings %s (%s, %s) inside the holding window" % (day.isoformat(), timing, status)
        for kind, moment in self.macro:
            if moment - timedelta(minutes=self.before_min) <= now <= moment + timedelta(minutes=self.after_min):
                return "%s at %s" % (kind, moment.strftime("%Y-%m-%d %H:%M ET"))
            if trade_type in self.macro_hold_types and now < moment and moment.date() <= hold_end and \
                    moment.date() > today:
                return "%s on %s inside the holding window" % (kind, moment.strftime("%Y-%m-%d"))
        return None
