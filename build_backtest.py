#!/usr/bin/env python3
"""Build a clean, backtest-ready dataset from the raw downloaded files.

Reads the RAW files (not the messy compiled CSV):
    data/AAPL/ibkr_1m/<year>/*.csv.gz                 1-minute underlying bars (IBKR)
    data/AAPL/theta/eod_volume_quote/<year>/*         daily option EOD quote + volume (ThetaData)
    data/AAPL/theta/open_interest/<year>/*            daily option open interest (ThetaData)

Writes (to <input>/backtest_ready/):

  1) AAPL_options_daily_backtest.csv      <- THE main file: one row per option contract per day
        trade_date, symbol, occ_symbol, expiration, dte, strike, right (C/P),
        open, high, low, close, volume, count, bid, ask, bid_size, ask_size,
        mid, spread, spread_pct, quote_valid, open_interest,
        underlying_open/high/low/close/volume, moneyness  (+ any extra numeric fields such as greeks)

  2) AAPL_underlying_1m.csv               <- clean 1-minute bars (timestamp_et, timestamp_utc, o/h/l/c/v)
        Minute bars cannot be merged into the daily option table without repeating every
        contract 390 times per day, so they are kept in their own clean file.
        Use --no-1m to skip it.

Cleaning applied
  * column names normalised to snake_case, every column converted to its proper type
  * dates as ISO YYYY-MM-DD, contract right as C / P, strike as float dollars
  * open interest joined onto the EOD rows by (trade_date, expiration, strike, right)
  * duplicate rows removed, rows sorted by trade_date, expiration, strike, right
  * exchange/condition code columns and empty columns dropped
  * underlying daily OHLCV built from the 1-minute bars (New York time) and joined by date
  * data-quality report printed at the end

Usage:
    uv run build_backtest_csv.py --input data/AAPL
    (needs pandas:  uv add pandas   or   pip install pandas)
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

try:
    import pandas as pd
except ImportError:
    raise SystemExit("pandas is required. Install it with:  uv add pandas   (or: pip install pandas)")

KEYS = ["trade_date", "expiration", "strike", "right"]
DROP_PATTERNS = re.compile(r"(_exchange$|_condition$|^created$|^timestamp$|^symbol$|^root$|^req_)")


# ----------------------------------------------------------------------------- reading

def snake(name: str) -> str:
    return re.sub(r"[^0-9a-zA-Z]+", "_", str(name)).strip("_").lower()


def date_from_name(path: Path):
    m = re.match(r"(\d{4})-?(\d{2})-?(\d{2})", path.name)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def read_any(path: Path):
    base = path.name.lower()
    if base.endswith(".gz"):
        base = base[:-3]
    try:
        if base.endswith(".csv"):
            return pd.read_csv(path)
        if base.endswith((".ndjson", ".jsonl")):
            return pd.read_json(path, lines=True, dtype=False, convert_dates=False)
        if base.endswith(".json"):
            return pd.read_json(path, dtype=False, convert_dates=False)
    except (pd.errors.EmptyDataError, ValueError):
        return None
    return None


def load_folder(root: Path, folder: str, stem_dates: bool = True) -> pd.DataFrame:
    files = sorted(p for p in root.rglob("*")
                   if p.is_file() and folder in p.relative_to(root).parts[:-1]
                   and "backtest_ready" not in p.parts and "compiled" not in p.parts)
    frames, skipped = [], 0
    for p in files:
        df = read_any(p)
        if df is None or df.empty:
            skipped += 1
            continue
        df.columns = [snake(c) for c in df.columns]
        if stem_dates:
            df["trade_date"] = date_from_name(p)
        frames.append(df)
    print(f"  {folder:18s} files={len(files):,} loaded={len(frames):,} empty/unreadable={skipped:,}")
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


# ----------------------------------------------------------------------------- cleaning

def to_num(df: pd.DataFrame, cols) -> None:
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")


def normalise_option_keys(df: pd.DataFrame, label: str) -> pd.DataFrame:
    missing = [c for c in ("expiration", "strike", "right") if c not in df.columns]
    if missing:
        raise SystemExit(f"[{label}] missing column(s) {missing}. Columns found: {list(df.columns)}\n"
                         "Send me the first 2 lines of one file and I will adjust the mapping.")
    df = df.copy()
    df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce")
    df["expiration"] = pd.to_datetime(df["expiration"], errors="coerce")
    df["strike"] = pd.to_numeric(df["strike"], errors="coerce").round(3)
    r = df["right"].astype(str).str.strip().str.upper().str[:1]
    df["right"] = r.where(r.isin(["C", "P"]))
    before = len(df)
    df = df.dropna(subset=KEYS)
    if len(df) != before:
        print(f"  [{label}] dropped {before - len(df):,} rows with an invalid date/expiration/strike/right")
    return df


def prepare_eod(eod: pd.DataFrame) -> pd.DataFrame:
    eod = normalise_option_keys(eod, "eod_volume_quote")
    drop = [c for c in eod.columns if DROP_PATTERNS.search(c) and c not in KEYS]
    eod = eod.drop(columns=drop)
    for c in eod.columns:
        if c in KEYS or c == "last_trade":
            continue
        eod[c] = pd.to_numeric(eod[c], errors="coerce")
    if "last_trade" in eod.columns:
        eod["last_trade"] = pd.to_datetime(eod["last_trade"], errors="coerce").dt.strftime("%Y-%m-%dT%H:%M:%S")
    eod = eod.drop_duplicates(subset=KEYS, keep="last")
    return eod


def prepare_oi(oi: pd.DataFrame) -> pd.DataFrame:
    oi = normalise_option_keys(oi, "open_interest")
    if "open_interest" not in oi.columns:
        raise SystemExit(f"[open_interest] no open_interest column. Columns found: {list(oi.columns)}")
    oi["open_interest"] = pd.to_numeric(oi["open_interest"], errors="coerce")
    return oi[KEYS + ["open_interest"]].drop_duplicates(subset=KEYS, keep="last")


def prepare_bars(bars: pd.DataFrame) -> pd.DataFrame:
    need = ["timestamp_utc", "open", "high", "low", "close", "volume"]
    missing = [c for c in need if c not in bars.columns]
    if missing:
        raise SystemExit(f"[ibkr_1m] missing column(s) {missing}. Columns found: {list(bars.columns)}")
    bars = bars[need].copy()
    bars["timestamp_utc"] = pd.to_datetime(bars["timestamp_utc"], utc=True, errors="coerce")
    to_num(bars, ["open", "high", "low", "close", "volume"])
    bars = bars.dropna(subset=["timestamp_utc", "open", "high", "low", "close"])
    bars = bars.drop_duplicates(subset=["timestamp_utc"], keep="last").sort_values("timestamp_utc")
    bars["timestamp_et"] = bars["timestamp_utc"].dt.tz_convert("America/New_York")
    return bars


def daily_from_bars(bars: pd.DataFrame) -> pd.DataFrame:
    b = bars.copy()
    b["trade_date"] = b["timestamp_et"].dt.tz_localize(None).dt.normalize()
    g = b.groupby("trade_date", sort=True)
    daily = pd.DataFrame({
        "underlying_open": g["open"].first(),
        "underlying_high": g["high"].max(),
        "underlying_low": g["low"].min(),
        "underlying_close": g["close"].last(),
        "underlying_volume": g["volume"].sum(),
    }).reset_index()
    return daily


# ----------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="Build clean backtest-ready CSV files")
    ap.add_argument("--input", default="data/AAPL", help="Symbol folder, e.g. data/AAPL")
    ap.add_argument("--symbol", default=None, help="Symbol (default: input folder name)")
    ap.add_argument("--outdir", default=None, help="Output folder (default: <input>/backtest_ready)")
    ap.add_argument("--no-1m", action="store_true", help="Do not write the clean 1-minute bars file")
    args = ap.parse_args()

    root = Path(args.input).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"Input folder not found: {root}")
    symbol = (args.symbol or root.name).upper()
    outdir = Path(args.outdir).expanduser().resolve() if args.outdir else root / "backtest_ready"
    outdir.mkdir(parents=True, exist_ok=True)

    print(f"Reading raw files under {root}")
    eod_raw = load_folder(root, "eod_volume_quote")
    oi_raw = load_folder(root, "open_interest")
    bars_raw = load_folder(root, "ibkr_1m", stem_dates=False)
    if eod_raw.empty:
        raise SystemExit("No usable eod_volume_quote data found.")

    eod = prepare_eod(eod_raw)
    print(f"EOD rows after cleaning: {len(eod):,}  | columns: {[c for c in eod.columns if c not in KEYS]}")

    # ---- join open interest ----
    if not oi_raw.empty:
        oi = prepare_oi(oi_raw)
        df = eod.merge(oi, on=KEYS, how="outer", validate="one_to_one")
        print(f"Open interest joined: {oi['open_interest'].notna().sum():,} OI values, "
              f"{len(df) - len(eod):,} contracts had OI but no EOD row (kept, quote fields blank)")
    else:
        df = eod
        df["open_interest"] = pd.NA
        print("WARN no open_interest data found")

    # ---- underlying daily + minute bars ----
    bars = None
    if not bars_raw.empty:
        bars = prepare_bars(bars_raw)
        df = df.merge(daily_from_bars(bars), on="trade_date", how="left")
        df["moneyness"] = (df["strike"] / df["underlying_close"]).round(6)
    else:
        print("WARN no ibkr_1m bars found; underlying columns will be missing")

    # ---- derived fields ----
    df["symbol"] = symbol
    df["dte"] = (df["expiration"] - df["trade_date"]).dt.days
    strike_milli = (df["strike"] * 1000).round().astype("int64").astype(str).str.zfill(8)
    df["occ_symbol"] = symbol + df["expiration"].dt.strftime("%y%m%d") + df["right"] + strike_milli
    if {"bid", "ask"} <= set(df.columns):
        valid = (df["bid"] > 0) & (df["ask"] > 0) & (df["ask"] >= df["bid"])
        df["quote_valid"] = valid.astype(int)
        df["mid"] = ((df["bid"] + df["ask"]) / 2).where(valid).round(4)
        df["spread"] = (df["ask"] - df["bid"]).where(valid).round(4)
        df["spread_pct"] = (df["spread"] / df["mid"]).round(6)

    # ---- tidy, order, sort ----
    df = df.dropna(axis=1, how="all")
    first = ["trade_date", "symbol", "occ_symbol", "expiration", "dte", "strike", "right"]
    price = ["open", "high", "low", "close", "volume", "count", "bid", "ask", "bid_size", "ask_size",
             "mid", "spread", "spread_pct", "quote_valid", "open_interest"]
    under = ["underlying_open", "underlying_high", "underlying_low", "underlying_close",
             "underlying_volume", "moneyness"]
    ordered = [c for c in first + price + under if c in df.columns]
    ordered += [c for c in df.columns if c not in ordered]  # extras (e.g. greeks, last_trade)
    df = df[ordered].drop_duplicates(subset=["trade_date", "expiration", "strike", "right"])
    df = df.sort_values(["trade_date", "expiration", "strike", "right"]).reset_index(drop=True)

    for c in ("volume", "count", "bid_size", "ask_size", "open_interest", "dte", "quote_valid", "underlying_volume"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce").round().astype("Int64")
    df["trade_date"] = df["trade_date"].dt.strftime("%Y-%m-%d")
    df["expiration"] = df["expiration"].dt.strftime("%Y-%m-%d")

    main_path = outdir / f"{symbol}_options_daily_backtest.csv"
    df.to_csv(main_path, index=False)
    print(f"\nWrote {len(df):,} rows x {len(df.columns)} columns -> {main_path}")

    if bars is not None and not args.no_1m:
        out = bars[["timestamp_et", "timestamp_utc", "open", "high", "low", "close", "volume"]].copy()
        out["timestamp_et"] = out["timestamp_et"].dt.strftime("%Y-%m-%dT%H:%M:%S%z")
        out["timestamp_utc"] = out["timestamp_utc"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        bars_path = outdir / f"{symbol}_underlying_1m.csv"
        out.to_csv(bars_path, index=False)
        print(f"Wrote {len(out):,} minute bars -> {bars_path}")

    # ---- data-quality report ----
    print("\n=== Data quality report ===")
    print(f"Date range           : {df['trade_date'].min()} .. {df['trade_date'].max()}  "
          f"({df['trade_date'].nunique()} trading days)")
    print(f"Contracts per day    : median {int(df.groupby('trade_date').size().median()):,}")
    if "quote_valid" in df.columns:
        print(f"Rows with valid quote: {df['quote_valid'].fillna(0).mean():.1%}")
    if "bid" in df.columns and "ask" in df.columns:
        print(f"Crossed (bid>ask)    : {int((df['bid'] > df['ask']).sum()):,}")
    if "open_interest" in df.columns:
        print(f"Rows missing OI      : {int(df['open_interest'].isna().sum()):,}")
    if "underlying_close" in df.columns:
        print(f"Rows missing underlying close: {int(df['underlying_close'].isna().sum()):,} "
              "(dates with no IBKR bars, e.g. holidays or gaps)")
    print(f"Strike range         : {df['strike'].min():g} .. {df['strike'].max():g}")


if __name__ == "__main__":
    main()