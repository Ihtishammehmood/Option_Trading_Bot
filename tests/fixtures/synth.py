"""SYNTHETIC dataset in the exact schema of the compiled files. FOR TESTS ONLY - never used for reported results."""
from __future__ import annotations
import os
import numpy as np
import pandas as pd
from src.options.greeks import bs_price


def _underlying(days, seed, drift, noise, gap, base=100.0, vol_switch=25):
    rng = np.random.default_rng(seed)
    out, px = [], base
    for di, d in enumerate(pd.bdate_range("2025-01-02", periods=days)):
        idx = pd.date_range(d + pd.Timedelta(hours=9, minutes=30), periods=390, freq="1min")
        px *= 1 + gap
        r = rng.normal(drift, noise, 390)
        c = px * np.exp(np.cumsum(r)); o = np.r_[px, c[:-1]]
        h = np.maximum(o, c) * (1 + 0.0002); l = np.minimum(o, c) * (1 - 0.0002)
        vm = 1.0 if di < vol_switch else 2.6
        v = rng.integers(8_000, 12_000, 390) * vm
        out.append(pd.DataFrame({"ts_et": idx, "open": o, "high": h, "low": l, "close": c, "volume": v.astype(float)}))
        px = c[-1]
    return pd.concat(out, ignore_index=True)


def make_dataset(root: str, symbols=("SPY", "QQQ", "AAPL"), days=45, seed=7, with_options=("AAPL",), drift=4e-5, noise=3e-4, gap=0.004):
    for k, s in enumerate(symbols):
        d = os.path.join(root, f"{s}_Compiled"); os.makedirs(d, exist_ok=True)
        u = _underlying(days, seed + k, drift, noise, gap)
        ut = pd.DataFrame({"trade_date": u.ts_et.dt.date, "ts_et": u.ts_et.astype("datetime64[ns]"),
                           "ts_utc": u.ts_et.dt.tz_localize("America/New_York").dt.tz_convert("UTC"),
                           "open": u.open, "high": u.high, "low": u.low, "close": u.close, "volume": u.volume, "source_file": "synthetic"})
        ut.to_parquet(os.path.join(d, f"{s}_underlying_1m.parquet"))
        if s not in with_options:
            continue
        rng = np.random.default_rng(seed + 100 + k)
        fridays = pd.date_range("2025-01-03", periods=14, freq="W-FRI")
        rows, meta = [], {}
        for day, g in u.groupby(u.ts_et.dt.normalize()):
            spot0 = g.close.iloc[0]
            exps = [e for e in fridays if 7 <= (e - day).days <= 28]
            strikes = np.arange(np.round(spot0 / 2.5) * 2.5 - 15, np.round(spot0 / 2.5) * 2.5 + 15.1, 2.5)
            ts = g.ts_et.to_numpy(); S = g.close.to_numpy()
            for e in exps:
                T = ((e + pd.Timedelta(hours=16)) - g.ts_et).dt.total_seconds().to_numpy() / (365 * 86400)
                for right in ("C", "P"):
                    for K in strikes:
                        cid = f"{s}{e:%y%m%d}{right}{int(K * 1000):08d}"
                        px = bs_price(S, K, T, 0.04, 0.0, 0.30, right == "C")
                        keep = rng.random(len(px)) < 0.92
                        n = keep.sum()
                        j = 1 + rng.normal(0, 0.003, (3, n))
                        pk = px[keep]
                        df = pd.DataFrame({"trade_date": day.date(), "ts_et": ts[keep], "contract_id": cid, "symbol": s,
                                           "expiration": e.date(), "strike": float(K), "right": right,
                                           "volume": rng.integers(1, 15, n), "high": pk * np.maximum(j[0], 1.002),
                                           "low": pk * np.minimum(j[1], 0.998), "vwap": pk * j[2], "count": rng.integers(1, 6, n),
                                           "close": pk, "open": pk, "source_file": "synthetic"})
                        df["ts_utc"] = df.ts_et.dt.tz_localize("America/New_York").dt.tz_convert("UTC")
                        rows.append(df); meta[cid] = (s, e.date(), float(K), right)
        o = pd.concat(rows, ignore_index=True)
        o = o[["trade_date", "ts_et", "ts_utc", "contract_id", "symbol", "expiration", "strike", "right", "volume", "high", "low",
               "vwap", "count", "close", "open", "source_file"]]
        o["volume"] = o["volume"].astype("int64"); o["count"] = o["count"].astype("int64")
        o.to_parquet(os.path.join(d, f"{s}_option_volume_1m.parquet"))
        pd.DataFrame([(c, *v) for c, v in meta.items()], columns=["contract_id", "symbol", "expiration", "strike", "right"]).to_parquet(
            os.path.join(d, f"{s}_contracts.parquet"))
    return root
