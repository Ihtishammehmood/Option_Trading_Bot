#!/usr/bin/env python3
"""
Intraday option-chain retriever using the Alpaca API.

Install:  pip install requests pandas tzdata
Keys:     set environment variables (get free keys at alpaca.markets -> Paper account)
            Windows (PowerShell):  $env:ALPACA_API_KEY="xxx"; $env:ALPACA_SECRET_KEY="yyy"
            Mac/Linux:             export ALPACA_API_KEY=xxx ALPACA_SECRET_KEY=yyy
          (or just paste them when the script asks)
Run:      python alpaca_options.py

Feeds:    indicative = free, ~15 min delayed (default)
          opra       = real-time, requires Alpaca "Algo Trader Plus"
          Set ALPACA_OPTIONS_FEED=opra to switch.
"""
from __future__ import annotations

import getpass
import os
import re
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

# --------------------------------------------------------------------------
# Universe
# --------------------------------------------------------------------------
EQUITIES = ["NVDA", "AAPL", "MSFT", "GOOGL", "AMD", "AVGO", "MU", "CRM",
            "CRWD", "META", "MSTR", "PLTR", "AMZN", "INTC", "TSLA"]
INDICES_ETFS = ["SPX", "SPY", "QQQ"]           # NDX excluded; VIX = context only
UNIVERSE = EQUITIES + INDICES_ETFS

RISK_FLAGS = {
    "MSTR": "HIGH RISK (70/100)",
    "AMZN": "UNRATED (newly added)",
    "INTC": "UNRATED (newly added)",
    "TSLA": "UNRATED (newly added)",
}
# Alpaca only supports US equity/ETF options, not cash-settled index options.
UNSUPPORTED = {"SPX": "Alpaca does not offer SPX index options. Use SPY as the closest proxy."}

NY = ZoneInfo("America/New_York")
OPEN, CLOSE = dtime(9, 30), dtime(16, 0)

DATA_BASE = "https://data.alpaca.markets"
PAPER = os.getenv("ALPACA_PAPER", "true").lower() != "false"
TRADE_BASE = "https://paper-api.alpaca.markets" if PAPER else "https://api.alpaca.markets"
FEED = os.getenv("ALPACA_OPTIONS_FEED", "indicative").lower()

OCC = re.compile(r"^(.*?)(\d{6})([CP])(\d{8})$")
COLS = ["type", "strike", "last", "bid", "ask", "volume", "open_interest",
        "iv", "delta", "gamma", "vega", "theta"]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Alpaca:
    def __init__(self, key: str, secret: str):
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                               "accept": "application/json"})

    def get(self, url: str, params: dict | None = None, retries: int = 4) -> dict:
        for i in range(retries):
            r = self.s.get(url, params=params, timeout=30)
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After", 2 ** (i + 1)))
                print(f"  Rate limited by Alpaca; waiting {wait:.0f}s...")
                time.sleep(wait)
                continue
            if r.status_code in (401, 403):
                raise SystemExit(
                    f"Alpaca auth/permission error ({r.status_code}): {r.text}\n"
                    "Check your keys. If using feed=opra, you need the paid OPRA plan.")
            if r.status_code >= 400:
                raise RuntimeError(f"Alpaca {r.status_code}: {r.text[:300]}")
            return r.json()
        raise RuntimeError("Alpaca rate limit persisted after retries")

    def paged(self, url: str, params: dict, list_key: str, max_pages: int = 20):
        """Yield items across pages (next_page_token)."""
        params = dict(params)
        for _ in range(max_pages):
            data = self.get(url, params)
            items = data.get(list_key) or []
            if isinstance(items, dict):
                yield from items.items()
            else:
                yield from items
            tok = data.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok


# --------------------------------------------------------------------------
# Data functions
# --------------------------------------------------------------------------
def market_is_open(now: datetime | None = None) -> bool:
    now = now or datetime.now(NY)
    return now.weekday() < 5 and OPEN <= now.time() <= CLOSE   # holidays not handled


def get_spot(api: Alpaca, ticker: str) -> float:
    d = api.get(f"{DATA_BASE}/v2/stocks/{ticker}/trades/latest", {"feed": "iex"})
    return float(d["trade"]["p"])


def list_contracts(api: Alpaca, ticker: str, **extra) -> list[dict]:
    params = {"underlying_symbols": ticker, "status": "active", "limit": 1000, **extra}
    return list(api.paged(f"{TRADE_BASE}/v2/options/contracts", params,
                          "option_contracts", max_pages=6))


def list_expirations(api: Alpaca, ticker: str, days_ahead: int = 60) -> list[str]:
    today = date.today()
    cs = list_contracts(api, ticker,
                        expiration_date_gte=today.isoformat(),
                        expiration_date_lte=(today + timedelta(days=days_ahead)).isoformat())
    return sorted({c["expiration_date"] for c in cs})


def fetch_chain(api: Alpaca, ticker: str, expiry: str, n: int) -> tuple[pd.DataFrame, float]:
    spot = get_spot(api, ticker)

    # 1) contracts for that expiry -> strike list + open interest
    contracts = list_contracts(api, ticker, expiration_date=expiry)
    oi = {c["symbol"]: c.get("open_interest") for c in contracts}
    strikes = sorted({float(c["strike_price"]) for c in contracts})
    if not strikes:
        raise RuntimeError(f"No contracts found for {ticker} {expiry}")
    i = min(range(len(strikes)), key=lambda j: abs(strikes[j] - spot))
    lo, hi = strikes[max(0, i - n)], strikes[min(len(strikes) - 1, i + n)]

    # 2) snapshots (quotes, trades, greeks, IV) for the strike window
    params = {"feed": FEED, "limit": 1000, "expiration_date": expiry,
              "strike_price_gte": lo, "strike_price_lte": hi}
    rows = []
    for sym, snap in api.paged(f"{DATA_BASE}/v1beta1/options/snapshots/{ticker}",
                               params, "snapshots"):
        m = OCC.match(sym)
        if not m:
            continue
        _, _, cp, k = m.groups()
        q, t = snap.get("latestQuote") or {}, snap.get("latestTrade") or {}
        g = snap.get("greeks") or {}
        bar = snap.get("dailyBar") or {}
        rows.append({
            "type": "CALL" if cp == "C" else "PUT",
            "strike": int(k) / 1000,
            "last": t.get("p"), "bid": q.get("bp"), "ask": q.get("ap"),
            "volume": bar.get("v"), "open_interest": oi.get(sym),
            "iv": snap.get("impliedVolatility"),
            "delta": g.get("delta"), "gamma": g.get("gamma"),
            "vega": g.get("vega"), "theta": g.get("theta"),
        })
    if not rows:
        raise RuntimeError("Alpaca returned no snapshots (market closed or no data on this feed).")

    df = pd.DataFrame(rows).sort_values(["type", "strike"]).reset_index(drop=True)
    df.insert(0, "ticker", ticker)
    df.insert(1, "expiry", expiry)
    df.insert(2, "timestamp_ny", datetime.now(NY).strftime("%Y-%m-%d %H:%M:%S"))
    df["spot"] = spot
    df["feed"] = FEED
    return df, spot


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
def get_credentials() -> tuple[str, str]:
    key = os.getenv("ALPACA_API_KEY") or input("Alpaca API key ID: ").strip()
    secret = os.getenv("ALPACA_SECRET_KEY") or getpass.getpass("Alpaca secret key: ").strip()
    if not key or not secret:
        sys.exit("API keys are required.")
    return key, secret


def choose_ticker() -> str:
    print("\nSelect a ticker:")
    for i, t in enumerate(UNIVERSE, 1):
        note = RISK_FLAGS.get(t) or ("not supported by Alpaca" if t in UNSUPPORTED else "")
        print(f"  {i:>2}. {t}" + (f"   <-- {note}" if note else ""))
    while True:
        raw = input("Enter number or symbol (q to quit): ").strip().upper()
        if raw == "Q":
            sys.exit(0)
        t = UNIVERSE[int(raw) - 1] if raw.isdigit() and 1 <= int(raw) <= len(UNIVERSE) else raw
        if t in UNSUPPORTED:
            print(f"  {UNSUPPORTED[t]}")
        elif t in UNIVERSE:
            return t
        elif t == "NDX":
            print("  NDX is excluded from the universe.")
        elif t == "VIX":
            print("  VIX is context-only, not selectable.")
        else:
            print("  Not in the October 2026 universe.")


def choose_expiry(exps: list[str]) -> str:
    shown = exps[:15]
    print("\nAvailable expirations:")
    for i, e in enumerate(shown, 1):
        print(f"  {i:>2}. {e}")
    raw = input("Pick one [default 1 = nearest]: ").strip()
    return shown[int(raw) - 1] if raw.isdigit() and 1 <= int(raw) <= len(shown) else shown[0]


def main() -> None:
    api = Alpaca(*get_credentials())
    ticker = choose_ticker()
    if ticker in RISK_FLAGS:
        print(f"\n!! {ticker}: {RISK_FLAGS[ticker]}")
    print(f"\nFeed: {FEED}" + ("  (15-min delayed)" if FEED == "indicative" else "  (real-time)"))
    if not market_is_open():
        print("Note: US market is closed (09:30-16:00 ET, Mon-Fri). Data may be the last snapshot.")

    print("\nLoading expirations...")
    exps = list_expirations(api, ticker)
    if not exps:
        sys.exit("No expirations returned.")
    expiry = choose_expiry(exps)

    n = input("Strikes each side of ATM [default 10]: ").strip()
    n = int(n) if n.isdigit() else 10
    poll = input("Poll every N seconds during market hours? (blank = once, min 30): ").strip()
    poll = max(30, int(poll)) if poll.isdigit() else 0

    while True:
        df, spot = fetch_chain(api, ticker, expiry, n)
        print(f"\n{ticker}  exp {expiry}  spot {spot:.2f}  [Alpaca/{FEED}]")
        with pd.option_context("display.max_rows", None, "display.width", 200):
            print(df[COLS].to_string(index=False))

        fname = f"{ticker}_{expiry}_alpaca_options.csv"
        df.to_csv(fname, mode="a", index=False, header=not os.path.exists(fname))
        print(f"\nAppended to {fname}")

        if not poll:
            break
        if not market_is_open():
            print("Market closed; stopping poll.")
            break
        time.sleep(poll)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except SystemExit:
        raise
    except Exception as e:
        print(f"\nFailed: {e}")