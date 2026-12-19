"""Event blackouts: manual YAML (macro/FOMC/CPI/custom) + optional earnings dates from IBKR WSH.
Neither ThetaData nor IBKR provides a macro/economic calendar, so macro blackouts are manual by necessity."""
from __future__ import annotations
import json
import re
from datetime import date, time
from pathlib import Path
import pandas as pd
import yaml

DATE_RE = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})")


def extract_earnings_dates(raw) -> list[date]:
    """Tolerant parse of a WSH JSON payload: any dict mentioning 'earnings' contributes the dates found in it. Unknown shape => []
    (an empty list means 'source answered, nothing found'; callers distinguish this from 'source unavailable')."""
    try:
        obj = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return []
    found: set[date] = set()
    def walk(n):
        if isinstance(n, dict):
            blob = " ".join(f"{k} {v}" for k, v in n.items() if not isinstance(v, (dict, list))).lower()
            if "earn" in blob:
                for v in n.values():
                    if isinstance(v, str):
                        m = DATE_RE.search(v)
                        if m:
                            try: found.add(date(int(m[1]), int(m[2]), int(m[3])))
                            except ValueError: pass
            for v in n.values(): walk(v)
        elif isinstance(n, list):
            for v in n: walk(v)
    walk(obj)
    return sorted(found)


class EventCalendar:
    def __init__(self, path: str | None = None, tz: str = "America/New_York"):
        self.tz = tz
        self.global_events: list[dict] = []
        self.symbol_events: dict[str, list[dict]] = {}
        self.earnings: dict[str, set[date] | None] = {}        # None = source unavailable for that symbol
        if path and Path(path).exists():
            d = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
            self.global_events = d.get("global") or []
            self.symbol_events = d.get("symbols") or {}

    def set_earnings(self, symbol: str, dates: list[date] | None):
        self.earnings[symbol] = None if dates is None else set(dates)

    def earnings_known(self, symbol: str) -> bool:
        return self.earnings.get(symbol) is not None

    def _window(self, ev: dict):
        d = pd.Timestamp(str(ev["date"])).date()
        s, e = time.fromisoformat(ev.get("start", "00:00")), time.fromisoformat(ev.get("end", "23:59"))
        return (pd.Timestamp.combine(pd.Timestamp(d), s).tz_localize(self.tz), pd.Timestamp.combine(pd.Timestamp(d), e).tz_localize(self.tz))

    def blocking(self, symbol: str, now_utc: pd.Timestamp) -> str | None:
        """Reason string if a blackout covers `now`, else None. Earnings TODAY block the symbol for the whole session
        (the strategy is intraday-only, so earnings on later days do not matter)."""
        for ev in list(self.global_events) + list(self.symbol_events.get(symbol, [])):
            a, b = self._window(ev)
            if a <= now_utc <= b:
                return f"event_blackout:{ev.get('name', 'event')}"
        et_date = now_utc.tz_convert(self.tz).date()
        if et_date in (self.earnings.get(symbol) or set()):
            return "event_blackout:earnings_today"
        return None
