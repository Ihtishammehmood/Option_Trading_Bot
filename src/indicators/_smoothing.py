import numpy as np
import pandas as pd
from scipy.signal import lfilter

def wilder(s: pd.Series, n: int) -> pd.Series:
    """Wilder smoothing seeded with the simple average of the first n valid values (standard definition).
    Leading NaNs are allowed; output is NaN until n valid observations exist. Causal."""
    x = s.to_numpy(dtype=float)
    out = np.full(len(x), np.nan)
    valid = np.flatnonzero(~np.isnan(x))
    if len(valid) < n:
        return pd.Series(out, index=s.index)
    i0 = valid[0] + n - 1
    seed = x[valid[0]:i0 + 1].mean()
    out[i0] = seed
    if i0 + 1 < len(x):
        a = 1.0 / n
        y, _ = lfilter([a], [1, -(1 - a)], x[i0 + 1:], zi=[(1 - a) * seed])
        out[i0 + 1:] = y
    return pd.Series(out, index=s.index)
