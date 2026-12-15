"""Per-day option trade-bar store with strictly causal point-in-time snapshots.

Dataset = 1-minute option TRADE bars (no quotes). A bar is knowable only at its bar_end.
"""
from __future__ import annotations
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import numpy as np
import pandas as pd
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from src.core.config import AppConfig
from src.data.normalization import dataset_paths

NEEDED = ["trade_date", "ts_et", "contract_id", "expiration", "strike", "right", "volume", "high", "low", "vwap",
          "count", "close", "open"]


def prepare_options(cfg: AppConfig, symbol: str, root=None, processed=None) -> Path:
    """One-off: rewrite the raw option file as hive-partitioned parquet by trade_date (raw is never modified)."""
    src = dataset_paths(cfg, symbol, root)["option_volume"]
    out = Path(processed or cfg.backtest.processed_dir) / symbol / "options"
    out.mkdir(parents=True, exist_ok=True)
    dset = ds.dataset(src, format="parquet")
    ds.write_dataset(dset.scanner(columns=NEEDED), out, format="parquet", partitioning=["trade_date"],
                     partitioning_flavor="hive", existing_data_behavior="overwrite_or_ignore", max_partitions=20000,
                     basename_template="part-{i}.parquet")
    return out


@dataclass
class ContractSeries:
    end: np.ndarray       # bar_end, datetime64[ns] (naive ET)
    open: np.ndarray; high: np.ndarray; low: np.ndarray; close: np.ndarray; vwap: np.ndarray
    volume: np.ndarray; count: np.ndarray; cumvol: np.ndarray; cumcount: np.ndarray


class OptionDay:
    def __init__(self, df: pd.DataFrame, bar_label: str, quality: list[dict]):
        d = df.copy()
        one = pd.Timedelta(minutes=1)
        d["bar_end"] = d["ts_et"] + one if bar_label == "start" else d["ts_et"]
        n0 = len(d)
        dup = d.duplicated(["contract_id", "bar_end"], keep="last")
        bad = (d[["open", "high", "low", "close", "vwap"]].isna().any(axis=1) | (d["close"] <= 0) | (d["high"] < d["low"])
               | d["volume"].isna() | (d["volume"] < 0))
        for what, m in (("duplicate_option_bar", dup), ("invalid_option_bar", bad & ~dup)):
            if m.any():
                quality.append({"timestamp": str(d.loc[m, "bar_end"].min()), "symbol": "", "issue": what, "count": int(m.sum())})
        d = d[~dup & ~bad].sort_values(["contract_id", "bar_end"])
        self.meta = d.drop_duplicates("contract_id")[["contract_id", "expiration", "strike", "right"]].copy()
        self.meta["expiration"] = pd.to_datetime(self.meta["expiration"])
        self.meta["option_type"] = self.meta["right"].str.upper().str[0].map({"C": "CALL", "P": "PUT"})
        self.series: dict[str, ContractSeries] = {}
        for cid, g in d.groupby("contract_id", sort=False):
            vol = g["volume"].to_numpy(float); cnt = g["count"].fillna(0).to_numpy(float)
            self.series[cid] = ContractSeries(
                g["bar_end"].to_numpy("datetime64[ns]"), g["open"].to_numpy(float), g["high"].to_numpy(float),
                g["low"].to_numpy(float), g["close"].to_numpy(float), g["vwap"].to_numpy(float), vol, cnt,
                np.cumsum(vol), np.cumsum(cnt))

    def snapshot(self, t: pd.Timestamp, option_type: str, dte_min: int, dte_max: int, window_min: int,
                 spot: float | None = None, max_moneyness: float = 0.30) -> pd.DataFrame:
        """State of each eligible contract using ONLY bars with bar_end <= t."""
        m = self.meta[self.meta["option_type"] == option_type]
        dte = (m["expiration"] - t.normalize()).dt.days
        m = m[(dte >= dte_min) & (dte <= dte_max)].assign(dte=dte)
        if spot:
            m = m[(m["strike"] / spot - 1).abs() <= max_moneyness]
        t64, w0 = np.datetime64(t), np.datetime64(t - pd.Timedelta(minutes=window_min))
        rows = []
        for r in m.itertuples(index=False):
            s = self.series.get(r.contract_id)
            if s is None:
                continue
            i = np.searchsorted(s.end, t64, side="right") - 1
            if i < 0:
                continue
            j = np.searchsorted(s.end, w0, side="right")      # window = bars with end in (t-window, t]
            hi, lo = (s.high[j:i + 1].max(), s.low[j:i + 1].min()) if j <= i else (np.nan, np.nan)
            rows.append((r.contract_id, r.expiration, r.strike, r.option_type, r.dte, pd.Timestamp(s.end[i]),
                         s.close[i], s.vwap[i], s.cumvol[i], s.cumcount[i], hi, lo))
        return pd.DataFrame(rows, columns=["contract_id", "expiration", "strike", "option_type", "dte", "last_bar_end",
                                           "last_price", "last_vwap", "day_volume", "day_trades", "win_high", "win_low"])

    def last_state(self, cid: str, t: pd.Timestamp) -> dict | None:
        """Last trade info for one contract as of t (for marking and stop evaluation)."""
        s = self.series.get(cid)
        if s is None:
            return None
        i = np.searchsorted(s.end, np.datetime64(t), side="right") - 1
        return None if i < 0 else {"bar_end": pd.Timestamp(s.end[i]), "close": s.close[i], "vwap": s.vwap[i]}

    def bars_between(self, cid: str, t0: pd.Timestamp, t1: pd.Timestamp) -> pd.DataFrame:
        """Completed bars whose START >= t0 and END <= t1 (first eligible bars after a decision at t0)."""
        s = self.series.get(cid)
        if s is None:
            return pd.DataFrame()
        a = np.searchsorted(s.end, np.datetime64(t0 + pd.Timedelta(minutes=1)), side="left")   # end >= t0+1m => start >= t0
        b = np.searchsorted(s.end, np.datetime64(t1), side="right")
        sl = slice(a, b)
        return pd.DataFrame({"bar_end": s.end[sl], "open": s.open[sl], "high": s.high[sl], "low": s.low[sl],
                             "close": s.close[sl], "vwap": s.vwap[sl], "volume": s.volume[sl]})

    def min_low_between(self, cid: str, t0: pd.Timestamp, t1: pd.Timestamp) -> float:
        b = self.bars_between(cid, t0, t1)
        return float(b["low"].min()) if len(b) else np.nan

    def max_high_between(self, cid: str, t0: pd.Timestamp, t1: pd.Timestamp) -> float:
        b = self.bars_between(cid, t0, t1)
        return float(b["high"].max()) if len(b) else np.nan


class OptionStore:
    """Loads one trading day at a time (processed partitions if prepared, else a filtered raw read)."""

    def __init__(self, cfg: AppConfig, symbol: str, root=None, processed=None, cache_days: int = 3):
        self.cfg, self.symbol = cfg, symbol
        self.processed = Path(processed or cfg.backtest.processed_dir) / symbol / "options"
        self.raw = dataset_paths(cfg, symbol, root)["option_volume"]
        self.quality: list[dict] = []
        self._load = lru_cache(maxsize=cache_days)(self._load_day)

    def _read(self, day: pd.Timestamp) -> pd.DataFrame:
        d = day.date()
        if self.processed.exists():
            part = self.processed / f"trade_date={d.isoformat()}"
            if not part.exists():
                return pd.DataFrame(columns=NEEDED)
            df = pd.read_parquet(part)
            df["trade_date"] = d
            return df
        return pq.read_table(self.raw, columns=NEEDED, filters=[("trade_date", "=", d)]).to_pandas()

    def _load_day(self, day: pd.Timestamp) -> OptionDay | None:
        df = self._read(day)
        if df.empty:
            self.quality.append({"timestamp": str(day), "symbol": self.symbol, "issue": "no_option_data_for_day", "count": 1})
            return None
        return OptionDay(df, self.cfg.data.bar_label, self.quality)

    def day(self, ts: pd.Timestamp) -> OptionDay | None:
        return self._load(pd.Timestamp(ts).normalize())
