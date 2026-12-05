"""Delta-based option tiers and their premium-risk limits."""

from dataclasses import dataclass


@dataclass(frozen=True)
class TierRules:
    min_abs_delta: float
    otm_max_abs_delta: float
    itm_min_abs_delta: float
    premium_stops: dict

    def __post_init__(self):
        if not 0 < self.min_abs_delta < self.otm_max_abs_delta < self.itm_min_abs_delta < 1:
            raise ValueError("tier delta bounds must satisfy 0 < min < OTM max < ITM min < 1")
        if set(self.premium_stops) != {"ITM", "ATM", "OTM"}:
            raise ValueError("premium stop percentages must define ITM, ATM, and OTM")
        if any(not 0 < value < 1 for value in self.premium_stops.values()):
            raise ValueError("premium stop percentages must be fractions between 0 and 1")

    @classmethod
    def from_config(cls, cfg):
        return cls(
            min_abs_delta=cfg.float("v27_contracts", "min_abs_delta"),
            otm_max_abs_delta=cfg.float("v27_contracts", "otm_max_abs_delta"),
            itm_min_abs_delta=cfg.float("v27_contracts", "itm_min_abs_delta"),
            premium_stops={
                "ITM": cfg.float("v27_contracts", "itm_premium_stop_pct"),
                "ATM": cfg.float("v27_contracts", "atm_premium_stop_pct"),
                "OTM": cfg.float("v27_contracts", "otm_premium_stop_pct"),
            },
        )

    def classify(self, delta):
        if delta is None:
            return None
        magnitude = abs(float(delta))
        if magnitude < self.min_abs_delta or magnitude > 1:
            return None
        if magnitude <= self.otm_max_abs_delta:
            return "OTM"
        if magnitude < self.itm_min_abs_delta:
            return "ATM"
        return "ITM"
