"""Refresh config/events.csv for the event-risk gate.

- CPI: the BLS release calendar (iCalendar). BLS answers 403 to plain clients, so the request uses curl_cffi with a
  browser TLS fingerprint (tested in the maties17 research, probe_20; parser from there).
- FOMC: the decision days in bot.cfg [events] fomc_dates at fomc_time (the Fed publishes them a year ahead).
- Earnings: yfinance gives the next date of each company; the Nasdaq earnings calendar for that date confirms it and
  gives the time (before the open or after the close). Confirmed dates are marked "confirmed", the rest "estimated".
Rows with status "manual" are kept as they are and always win. On any failure the previous file stays in use.

Run by hand from the bot folder:  python tools/update_events.py
"""

import logging
import os
import re
import sys
from datetime import date, datetime

BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from core.events import read_events, write_events  # noqa: E402
from settings import ET, Config, setup_logging  # noqa: E402

logger = logging.getLogger("update_events")

NASDAQ_TIMING = {"time-pre-market": "bmo", "time-after-hours": "amc", "time-not-supplied": "unknown"}


def parse_ics(text):
    unfolded = re.sub(r"\r?\n[ \t]", "", text or "")
    events = []
    for block in unfolded.split("BEGIN:VEVENT")[1:]:
        block = block.split("END:VEVENT")[0]
        fields = {}
        for line in block.splitlines():
            if ":" not in line:
                continue
            head, _, value = line.partition(":")
            name, _, params = head.partition(";")
            fields[name.strip().upper()] = (params, value.strip())
        if "DTSTART" in fields and "SUMMARY" in fields:
            summary = fields["SUMMARY"][1].replace("\\,", ",").replace("\\;", ";")
            events.append({"start": fields["DTSTART"][1], "summary": summary})
    return events


def ics_moment(value):
    """BLS writes local New York times (TZID US-Eastern); read them as America/New_York."""
    if re.fullmatch(r"\d{8}", value):
        return datetime.strptime(value, "%Y%m%d").date(), None
    if value.endswith("Z"):
        moment = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=__import__("datetime").timezone.utc)
        moment = moment.astimezone(ET)
        return moment.date(), moment
    moment = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=ET)
    return moment.date(), moment


def fetch_cpi(cfg):
    from curl_cffi import requests as cffi_requests
    url = cfg.str("events", "bls_ics_url")
    pattern = re.compile(cfg.str("events", "cpi_title_regex"))
    response = cffi_requests.get(url, impersonate="chrome", timeout=45)
    if response.status_code != 200:
        raise RuntimeError("BLS calendar returned HTTP %s" % response.status_code)
    rows = []
    today = datetime.now(ET).date()
    for event in parse_ics(response.text):
        if not pattern.search(event["summary"]):
            continue
        day, moment = ics_moment(event["start"])
        if day < today:
            continue
        rows.append({"type": "CPI", "symbol": "", "date": day.isoformat(),
                     "time_et": moment.strftime("%H:%M") if moment else "08:30", "timing": "bmo",
                     "status": "confirmed", "source": "bls.gov ics", "note": event["summary"]})
    return rows


def fomc_rows(cfg):
    today = datetime.now(ET).date()
    time_et = cfg.str("events", "fomc_time")
    rows = []
    for text in cfg.list("events", "fomc_dates"):
        day = datetime.strptime(text, "%Y-%m-%d").date()
        if day >= today:
            rows.append({"type": "FOMC", "symbol": "", "date": day.isoformat(), "time_et": time_et, "timing": "intraday",
                         "status": "confirmed", "source": "federalreserve.gov calendar (cfg)", "note": "FOMC decision"})
    return rows


def fetch_earnings(cfg, companies):
    import yfinance as yf
    from curl_cffi import requests as cffi_requests
    for noisy in ("yfinance", "peewee", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    today = datetime.now(ET).date()
    nasdaq_url = cfg.str("events", "nasdaq_earnings_url")
    found = {}
    for symbol in companies:
        try:
            cal = yf.Ticker(symbol).calendar
        except Exception as exc:  # yfinance raises many types on network or parsing problems
            logger.warning("yfinance calendar failed for %s: %s", symbol, exc)
            continue
        dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if not dates:
            continue
        upcoming = sorted(d for d in dates if isinstance(d, date) and d >= today)
        if upcoming:
            found[symbol] = upcoming[0]
    nasdaq = {}
    failures = 0
    for day in sorted(set(found.values())):
        if failures >= 2:
            logger.warning("Nasdaq earnings calendar skipped for %s after 2 failures in a row", day)
            continue
        try:
            response = cffi_requests.get(nasdaq_url + day.isoformat(), impersonate="chrome", timeout=15)
            rows = ((response.json().get("data") or {}).get("rows")) or [] if response.status_code == 200 else []
            failures = 0 if response.status_code == 200 else failures + 1
        except Exception as exc:  # network and JSON errors; the yfinance date stays as estimated
            logger.warning("Nasdaq earnings calendar failed for %s: %s", day, str(exc)[:120])
            rows = []
            failures += 1
        nasdaq[day] = {row.get("symbol"): row.get("time") for row in rows}
    out = []
    for symbol, day in sorted(found.items()):
        confirmed = symbol in nasdaq.get(day, {})
        timing = NASDAQ_TIMING.get(nasdaq.get(day, {}).get(symbol), "unknown") if confirmed else "unknown"
        out.append({"type": "EARNINGS", "symbol": symbol, "date": day.isoformat(), "time_et": "",
                    "timing": timing, "status": "confirmed" if confirmed else "estimated",
                    "source": "nasdaq.com" if confirmed else "yfinance", "note": ""})
    missing = sorted(set(companies) - set(found))
    if missing:
        logger.warning("No earnings date found for: %s", ", ".join(missing))
    return out


def refresh(cfg):
    companies = [s.upper() for s in cfg.list("watchlist", "companies")]
    old = read_events()
    manual = [r for r in old if (r.get("status") or "").lower() == "manual"]
    manual_keys = {(r.get("type", "").upper(), r.get("symbol", "").upper()) for r in manual}
    rows = []
    notes = []
    try:
        cpi = fetch_cpi(cfg)
        rows.extend(cpi)
        notes.append("CPI %d" % len(cpi))
    except Exception as exc:  # keep the previous CPI rows when BLS is not reachable
        logger.error("CPI refresh failed: %s", exc)
        rows.extend(r for r in old if r.get("type") == "CPI")
        notes.append("CPI kept from the previous file")
    fomc = fomc_rows(cfg)
    rows.extend(fomc)
    notes.append("FOMC %d" % len(fomc))
    earnings = fetch_earnings(cfg, companies)
    if earnings:
        rows.extend(r for r in earnings if ("EARNINGS", r["symbol"]) not in manual_keys)
        notes.append("earnings %d (%d confirmed)" % (len(earnings), sum(1 for r in earnings if r["status"] == "confirmed")))
    else:
        rows.extend(r for r in old if r.get("type") == "EARNINGS" and (r.get("status") or "").lower() != "manual")
        notes.append("earnings kept from the previous file")
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M")
    for row in rows:
        row["fetched_at"] = stamp
    rows.extend(manual)
    rows.sort(key=lambda r: (r.get("date", ""), r.get("type", ""), r.get("symbol", "")))
    write_events(rows)
    return ", ".join(notes)


def main():
    setup_logging("update_events")
    cfg = Config()
    summary = refresh(cfg)
    logger.info("events.csv updated: %s", summary)
    for row in read_events():
        logger.info("%s %s %s %s %s (%s)", row["date"], row["type"], row["symbol"], row["time_et"], row["timing"],
                    row["status"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
