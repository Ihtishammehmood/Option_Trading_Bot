"""Cross-provider reconciliation and freshness rules. Every decision is explicit and returned (never silently resolved)."""
from __future__ import annotations
from dataclasses import dataclass, field
import pandas as pd


@dataclass
class SpotRecon:
    price: float | None
    source: str | None
    status: str                       # OK | SINGLE_SOURCE | DISCREPANCY | NO_DATA
    discrepancy_bps: float | None = None
    flags: list[str] = field(default_factory=list)

    @property
    def safe(self) -> bool:
        return self.status in ("OK", "SINGLE_SOURCE") and self.price is not None


def reconcile_spot(primary: float | None, secondary: float | None, tol_bps: float, primary_name="ibkr", secondary_name="thetadata",
                   require_both: bool = False) -> SpotRecon:
    """Source priority: `primary` (IBKR) wins. If both exist and differ by more than tol_bps the observation is flagged UNSAFE
    (signals for that symbol are rejected this cycle)."""
    p_ok, s_ok = primary is not None and primary > 0, secondary is not None and secondary > 0
    if not p_ok and not s_ok:
        return SpotRecon(None, None, "NO_DATA", flags=["no_spot_from_any_provider"])
    if p_ok and s_ok:
        bps = abs(primary - secondary) / primary * 1e4
        if bps > tol_bps:
            return SpotRecon(primary, primary_name, "DISCREPANCY", bps, [f"{primary_name}_vs_{secondary_name}_{bps:.1f}bps>{tol_bps}"])
        return SpotRecon(primary, primary_name, "OK", bps)
    if require_both:
        return SpotRecon(primary if p_ok else secondary, primary_name if p_ok else secondary_name, "NO_DATA", flags=["second_source_missing"])
    return SpotRecon(primary if p_ok else secondary, primary_name if p_ok else secondary_name, "SINGLE_SOURCE",
                     flags=[f"only_{primary_name if p_ok else secondary_name}_available"])


def age_seconds(ts_utc: pd.Timestamp | None, now_utc: pd.Timestamp) -> float | None:
    return None if ts_utc is None else (now_utc - ts_utc).total_seconds()


def is_fresh(ts_utc: pd.Timestamp | None, now_utc: pd.Timestamp, max_age_s: float, allow_future_s: float = 5.0) -> bool:
    a = age_seconds(ts_utc, now_utc)
    return a is not None and -allow_future_s <= a <= max_age_s


def reconcile_levels(bars_high: float, bars_low: float, ref_high: float, ref_low: float, tol: float = 0.0015) -> list[str]:
    """Compare previous-day high/low derived from intraday bars with an independent daily source (yfinance)."""
    flags = []
    if ref_high and abs(bars_high - ref_high) / ref_high > tol: flags.append(f"PDH_mismatch bars={bars_high:.2f} ref={ref_high:.2f}")
    if ref_low and abs(bars_low - ref_low) / ref_low > tol: flags.append(f"PDL_mismatch bars={bars_low:.2f} ref={ref_low:.2f}")
    return flags


@dataclass
class VolumeCalibration:
    scale: float
    status: str            # OK | LOT_SCALED | MISMATCH | INSUFFICIENT_OVERLAP
    ratio: float | None = None
    overlap_bars: int = 0

    @property
    def safe(self) -> bool:
        return self.status in ("OK", "LOT_SCALED", "INSUFFICIENT_OVERLAP")


def calibrate_volume(reference: pd.DataFrame, other: pd.DataFrame, min_overlap: int = 120) -> VolumeCalibration:
    """Compare per-minute volume of two providers over their overlapping bars and decide the factor that converts `other` to
    `reference` units. RVOL divides today's volume by history, so mixing a feed in lots of 100 (or a venue subset) with a
    consolidated history would silently corrupt every RVOL gate:
       ratio in [0.7, 1.43]  -> same units (OK)           ratio ~ 100 or ~ 0.01 -> known lot-size difference (rescaled, flagged)
       anything else         -> MISMATCH (symbol is blocked, nothing is guessed)."""
    if reference is None or other is None or reference.empty or other.empty:
        return VolumeCalibration(1.0, "INSUFFICIENT_OVERLAP")
    m = reference[["bar_start", "volume"]].merge(other[["bar_start", "volume"]], on="bar_start", suffixes=("_ref", "_oth"))
    m = m[(m["volume_ref"] > 0) & (m["volume_oth"] > 0)]
    if len(m) < min_overlap:
        return VolumeCalibration(1.0, "INSUFFICIENT_OVERLAP", None, len(m))
    ratio = float(m["volume_ref"].sum() / m["volume_oth"].sum())
    if 0.7 <= ratio <= 1.43:
        return VolumeCalibration(1.0, "OK", ratio, len(m))
    for lot in (100.0, 0.01):
        if abs(ratio / lot - 1) <= 0.3:
            return VolumeCalibration(lot, "LOT_SCALED", ratio, len(m))
    return VolumeCalibration(1.0, "MISMATCH", ratio, len(m))
