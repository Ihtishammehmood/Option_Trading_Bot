import numpy as np, pandas as pd, pytest

def make_1m(days=30, seed=0, start="2025-01-02"):
    """SYNTHETIC fixture bars (tests only - never used for results)."""
    rng = np.random.default_rng(seed)
    rows = []
    for d in pd.bdate_range(start, periods=days):
        idx = pd.date_range(d + pd.Timedelta(hours=9, minutes=30), periods=390, freq="1min")
        c = 100 + np.cumsum(rng.normal(0, .05, 390))
        o = np.r_[c[0], c[:-1]]
        h, l = np.maximum(o, c) + .02, np.minimum(o, c) - .02
        rows.append(pd.DataFrame({"bar_start": idx, "open": o, "high": h, "low": l, "close": c,
                                  "volume": rng.integers(100, 1000, 390).astype(float)}))
    df = pd.concat(rows, ignore_index=True)
    df["bar_end"] = df["bar_start"] + pd.Timedelta(minutes=1)
    df["symbol"] = "TEST"
    return df

@pytest.fixture
def bars1m():
    return make_1m()
