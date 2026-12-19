"""In-memory + parquet-cached 1-minute underlying bars for the live system (same schema as the Phase-1 loader)."""
from __future__ import annotations
import logging
from dataclasses import dataclass, field
from pathlib import Path
import pandas as pd

log = logging.getLogger("data_quality")
COLS = ["symbol", "bar_start", "bar_end", "timestamp_utc", "open", "high", "low", "close", "volume"]


@dataclass
class MergeReport:
    added: int = 0
    duplicates: int = 0
    revised: int = 0
    out_of_order: int = 0
    invalid: int = 0
    flags: list[str] = field(default_factory=list)


def _finish(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    df = df.copy()
    df["symbol"] = symbol
    df["bar_end"] = df["bar_start"] + pd.Timedelta(minutes=1)
    df["timestamp_utc"] = df["bar_end"].dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")
    return df[COLS]


class BarStore:
    def __init__(self, cache_dir: str | None = None, revision_tol: float = 0.001):
        self.frames: dict[str, pd.DataFrame] = {}
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.tol = revision_tol

    def frame(self, symbol: str, up_to: pd.Timestamp | None = None) -> pd.DataFrame:
        """Bars whose END is <= up_to (ET naive). Never exposes bars that complete after the decision boundary."""
        f = self.frames.get(symbol)
        if f is None:
            return pd.DataFrame({
                "symbol": pd.Series(dtype="object"),
                "bar_start": pd.Series(dtype="datetime64[ns]"),
                "bar_end": pd.Series(dtype="datetime64[ns]"),
                "timestamp_utc": pd.Series(dtype="datetime64[ns, UTC]"),
                **{c: pd.Series(dtype="float64") for c in ("open", "high", "low", "close", "volume")},
            })
        return f if up_to is None else f[f["bar_end"] <= up_to]

    def seed(self, symbol: str, df: pd.DataFrame):
        self.frames[symbol] = df[COLS].sort_values("bar_start").drop_duplicates("bar_start", keep="last").reset_index(drop=True)

    def last_bar_end(self, symbol: str) -> pd.Timestamp | None:
        f = self.frames.get(symbol)
        return None if f is None or f.empty else f["bar_end"].iloc[-1]

    def merge(self, symbol: str, new: pd.DataFrame, now_et: pd.Timestamp | None = None, source: str = "", volume_scale: float = 1.0) -> MergeReport:
        """Merge new 1m bars. Drops invalid bars and bars not yet complete at `now_et`; de-duplicates; records revisions & ordering issues."""
        rep = MergeReport()
        if new is None or new.empty:
            return rep
        n = new[["bar_start", "open", "high", "low", "close", "volume"]].copy()
        n["bar_start"] = pd.to_datetime(n["bar_start"])
        if volume_scale != 1.0:
            n["volume"] = n["volume"] * volume_scale            # calibrated unit difference between providers (see calibrate_volume)
        bad = (n[["open", "high", "low", "close"]].isna().any(axis=1) | (n[["open", "high", "low", "close"]] <= 0).any(axis=1) |
               (n["high"] < n["low"]) | n["volume"].isna() | (n["volume"] < 0))
        rep.invalid = int(bad.sum()); n = n[~bad]
        if now_et is not None:                                        # drop the still-forming bar
            n = n[n["bar_start"] + pd.Timedelta(minutes=1) <= now_et]
        if n.empty:
            return rep
        n = n.sort_values("bar_start")
        rep.duplicates += int(n.duplicated("bar_start").sum()); n = n.drop_duplicates("bar_start", keep="last")
        old = self.frames.get(symbol)
        if old is not None and not old.empty:
            last = old["bar_start"].iloc[-1]
            rep.out_of_order = int((n["bar_start"] < last).sum())
            m = n.merge(old[["bar_start", "close", "volume"]], on="bar_start", how="inner", suffixes=("", "_old"))
            rep.duplicates += len(m)
            rep.revised = int(((m["close"] - m["close_old"]).abs() / m["close_old"] > self.tol).sum())
            if rep.revised:
                rep.flags.append(f"{rep.revised} bars revised >{self.tol:.2%} vs existing ({source})")
            add = n[~n["bar_start"].isin(old["bar_start"])]
            rep.added = len(add)
            keep = old[~old["bar_start"].isin(n["bar_start"])]
            n_all = pd.concat([keep, _finish(n, symbol)], ignore_index=True)      # incoming (fresher) copy replaces existing
            self.frames[symbol] = n_all.sort_values("bar_start").reset_index(drop=True)
        else:
            rep.added = len(n); self.frames[symbol] = _finish(n, symbol).sort_values("bar_start").reset_index(drop=True)
        if rep.flags or rep.invalid:
            log.warning("bar merge %s: %s", symbol, rep)
        return rep

    def missing_minutes(self, symbol: str, session_open: pd.Timestamp, upto: pd.Timestamp) -> int:
        """Missing 1m bars in [session_open, upto) for today's session (ET naive). >0 means indicators may be unreliable."""
        f = self.frames.get(symbol)
        expected = int((upto - session_open).total_seconds() // 60)
        if f is None or expected <= 0:
            return max(expected, 0)
        have = f[(f["bar_start"] >= session_open) & (f["bar_start"] < upto)]["bar_start"].nunique()
        return max(expected - have, 0)

    def save(self, symbol: str):
        if self.cache_dir and symbol in self.frames:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.frames[symbol].to_parquet(self.cache_dir / f"{symbol}_1m.parquet")

    def load_cache(self, symbol: str) -> bool:
        p = self.cache_dir / f"{symbol}_1m.parquet" if self.cache_dir else None
        if p and p.exists():
            self.frames[symbol] = pd.read_parquet(p); return True
        return False

    # ------------------------------------------------------------------ session integrity
    def coverage(self, symbol: str, day, expected_minutes: int, open_minute: int = 570) -> float:
        f = self.frames.get(symbol)
        if f is None or expected_minutes <= 0:
            return 0.0
        d = pd.Timestamp(day).normalize()
        s = f[(f["bar_start"] >= d + pd.Timedelta(minutes=open_minute)) & (f["bar_start"] < d + pd.Timedelta(minutes=open_minute + expected_minutes))]
        return s["bar_start"].nunique() / expected_minutes

    def missing_sessions(self, symbol: str, sessions: list[tuple], min_cov: float) -> list:
        """Sessions (date, expected_minutes) whose stored coverage is below min_cov -> need (re)fetching."""
        return [d for d, m in sessions if self.coverage(symbol, d, m) < min_cov]

    def drop_sessions(self, symbol: str, days: list) -> int:
        f = self.frames.get(symbol)
        if f is None or f.empty or not days:
            return 0
        dn = f["bar_start"].dt.normalize()
        mask = dn.isin([pd.Timestamp(d).normalize() for d in days])
        self.frames[symbol] = f[~mask].reset_index(drop=True)
        return int(mask.sum())
