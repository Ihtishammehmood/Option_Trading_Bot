"""Dataset inspection, validation and sufficiency assessment. Reports facts only; never repairs silently."""
from __future__ import annotations
from pathlib import Path
import pandas as pd
import pyarrow.parquet as pq
from src.data.schemas import SPEC_OPTION_FIELDS

# Which spec fields can be sourced from which raw columns of the compiled option-volume file.
_SPEC_TO_RAW = {"last": "close", "volume": "volume"}


def inspect_file(path: Path, key_cols: list[str] | None = None, ts_col: str = "ts_utc",
                 contract_col: str | None = None, symbol_col: str | None = None) -> dict:
    pf = pq.ParquetFile(path)
    cols = [f.name for f in pf.schema_arrow]
    nulls: dict[str, int] = {c: 0 for c in cols}
    tmin = tmax = None
    contracts: set = set()
    symbols: set = set()
    keys = []
    for batch in pf.iter_batches(batch_size=2_000_000):
        b = batch.to_pandas()
        for c in cols:
            nulls[c] += int(b[c].isna().sum())
        if ts_col in b:
            lo, hi = b[ts_col].min(), b[ts_col].max()
            tmin = lo if tmin is None or lo < tmin else tmin
            tmax = hi if tmax is None or hi > tmax else tmax
        if contract_col:
            contracts.update(b[contract_col].unique())
        if symbol_col:
            symbols.update(b[symbol_col].unique())
        if key_cols:
            keys.append(b[key_cols])
    dups = int(pd.concat(keys).duplicated().sum()) if keys else None
    res = pd.Series(sorted(pd.concat(keys)[ts_col].unique())[:2000]) if keys and ts_col in key_cols else None
    resolution = None
    if res is not None and len(res) > 2:
        resolution = str(res.diff().mode().iloc[0])
    return {
        "file": path.name, "rows": pf.metadata.num_rows, "columns": ", ".join(cols),
        "start": tmin, "end": tmax, "symbols": ", ".join(sorted(map(str, symbols))) or "",
        "contracts": len(contracts) if contract_col else "", "missing_values": sum(nulls.values()),
        "null_by_column": {k: v for k, v in nulls.items() if v}, "duplicates": dups,
        "timestamp_resolution": resolution,
    }


def validate_underlying(df: pd.DataFrame) -> pd.DataFrame:
    """Row-level problems in 1m underlying bars -> DataFrame(timestamp, issue)."""
    issues = []
    def add(mask, name):
        for t in df.loc[mask, "ts_et"]:
            issues.append((t, name))
    add(df.duplicated("ts_et", keep=False), "duplicate_timestamp")
    add((df["high"] < df["low"]) | (df["high"] < df[["open", "close"]].max(axis=1)) |
        (df["low"] > df[["open", "close"]].min(axis=1)), "ohlc_inconsistent")
    add(df[["open", "high", "low", "close"]].le(0).any(axis=1), "non_positive_price")
    add(df["volume"] < 0, "negative_volume")
    add(df[["open", "high", "low", "close", "volume"]].isna().any(axis=1), "missing_value")
    s = df["ts_et"].reset_index(drop=True)
    add((s.diff() < pd.Timedelta(0)).set_axis(df.index), "out_of_order")
    return pd.DataFrame(issues, columns=["timestamp", "issue"])


def session_coverage(df: pd.DataFrame, open_min=570, close_min=960) -> pd.DataFrame:
    """Per-day regular-session minutes present vs expected (flags gaps / half days)."""
    m = df["ts_et"].dt.hour * 60 + df["ts_et"].dt.minute
    reg = df[(m >= open_min) & (m <= close_min)]
    g = reg.groupby(reg["ts_et"].dt.normalize()).agg(bars=("ts_et", "size"), first=("ts_et", "min"), last=("ts_et", "max"))
    g["expected"] = close_min - open_min
    g["coverage_pct"] = (100 * g["bars"] / g["expected"]).round(1)
    return g


def check_bar_label(df: pd.DataFrame) -> dict:
    """Evidence for whether ts_et labels bar START (first=09:30) or END (first=09:31 / last=16:00)."""
    t = df["ts_et"]
    hm = t.dt.hour * 60 + t.dt.minute
    return {"has_0930": bool((hm == 570).any()), "has_1600": bool((hm == 960).any()),
            "has_1559": bool((hm == 959).any()), "has_0931": bool((hm == 571).any()),
            "interpretation": ("start-labelled" if (hm == 570).any() and not (hm == 960).any() else
                               "end-labelled" if (hm == 960).any() and not (hm == 570).any() else "AMBIGUOUS")}


def check_utc_consistency(df: pd.DataFrame) -> int:
    """Count rows where ts_utc != ts_et localised to America/New_York."""
    exp = df["ts_et"].dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")
    return int((exp != df["ts_utc"]).sum())


def sufficiency_assessment(option_columns: list[str]) -> pd.DataFrame:
    """Map each field the strategy spec needs to availability in the dataset and its consequence."""
    present = set(option_columns)
    consequence = {
        "bid": "No quote-level fills. Use documented bar-based fill model with conservative slippage; spread filter cannot be evaluated.",
        "ask": "As bid. Entry cannot reference historical ask.",
        "open_interest": "Min-OI filter cannot be evaluated; must be disabled/flagged (or sourced externally if you provide it).",
        "implied_volatility": "IV / IV rank / IV percentile unavailable from data; only estimable by inverting prices (labelled estimate, last-trade based).",
        "delta": "Delta filter requires estimated Greeks (Black-Scholes on trade price) - labelled estimates, not exchange Greeks.",
        "gamma": "Estimated only.", "theta": "Estimated only.", "vega": "Estimated only.",
        "underlying_price": "Available by joining underlying_1m at the option bar timestamp.",
        "contract_multiplier": "Not in files; must come from contract metadata. Assuming 100 is NOT allowed - needs an input.",
        "last": "Provided as 1m bar close (last trade in minute; stale if no trades).",
        "volume": "Provided per 1m bar (cumulative-to-time must be computed causally).",
    }
    rows = []
    for f in SPEC_OPTION_FIELDS:
        raw = _SPEC_TO_RAW.get(f, f)
        if f == "underlying_price":
            status = "DERIVABLE (join)"
        elif raw in present:
            status = "PROVIDED"
        else:
            status = "MISSING"
        rows.append({"field": f, "status": status, "impact": consequence.get(f, "")})
    return pd.DataFrame(rows)
