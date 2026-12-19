"""Readers + normalisation. Original files are never modified; source columns are preserved."""
from __future__ import annotations
from pathlib import Path
import pandas as pd
from src.core.config import AppConfig
from src.core.exceptions import DataError
from src.core.timestamps import et_naive_to_utc, minutes_since_midnight, parse_hhmm


def dataset_paths(cfg: AppConfig, symbol: str, root: str | Path | None = None) -> dict[str, Path]:
    base = Path(root or cfg.data.root) / cfg.data.compiled_dir_pattern.format(symbol=symbol)
    return {
        "underlying": base / cfg.data.underlying_file.format(symbol=symbol),
        "option_volume": base / cfg.data.option_volume_file.format(symbol=symbol),
        "contracts": base / cfg.data.contracts_file.format(symbol=symbol),
    }


def _require(path: Path) -> Path:
    if not path.exists():
        raise DataError(f"Missing dataset file: {path}")
    return path


def load_underlying_1m(cfg: AppConfig, symbol: str, root=None, start=None, end=None) -> pd.DataFrame:
    """Return 1-minute underlying bars with canonical columns plus `bar_start`/`bar_end` (ET, naive).

    `bar_end` (= moment the bar is complete and its values become knowable) is what all
    no-lookahead logic must key on.
    """
    df = pd.read_parquet(_require(dataset_paths(cfg, symbol, root)["underlying"]))
    df = df.sort_values("ts_et", kind="stable").drop_duplicates("ts_et", keep="last")
    one = pd.Timedelta(minutes=1)
    if cfg.data.bar_label == "start":
        df["bar_start"], df["bar_end"] = df["ts_et"], df["ts_et"] + one
    else:
        df["bar_start"], df["bar_end"] = df["ts_et"] - one, df["ts_et"]
    o, c = parse_hhmm(cfg.market.session_open), parse_hhmm(cfg.market.session_close)
    m = minutes_since_midnight(df["bar_start"])
    df = df[(m >= o) & (m < c)]
    if start is not None:
        df = df[df["bar_start"] >= pd.Timestamp(start)]
    if end is not None:
        df = df[df["bar_start"] < pd.Timestamp(end) + pd.Timedelta(days=1)]
    df["symbol"] = symbol
    df["timestamp_utc"] = et_naive_to_utc(df["bar_end"])
    keep = ["symbol", "bar_start", "bar_end", "timestamp_utc", "open", "high", "low", "close", "volume"]
    return df[keep].reset_index(drop=True)


def load_option_volume_1m(cfg: AppConfig, symbol: str, root=None) -> pd.DataFrame:
    """1-minute option TRADE bars (no bid/ask/Greeks/IV/OI in this dataset). `right` -> CALL/PUT."""
    df = pd.read_parquet(_require(dataset_paths(cfg, symbol, root)["option_volume"]))
    df["option_type"] = df["right"].str.upper().str[0].map({"C": "CALL", "P": "PUT"})
    return df.sort_values(["ts_utc", "contract_id"], kind="stable").reset_index(drop=True)


def load_contracts(cfg: AppConfig, symbol: str, root=None) -> pd.DataFrame:
    df = pd.read_parquet(_require(dataset_paths(cfg, symbol, root)["contracts"]))
    df["option_type"] = df["right"].str.upper().str[0].map({"C": "CALL", "P": "PUT"})
    return df
