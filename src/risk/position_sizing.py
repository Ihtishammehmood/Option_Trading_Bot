from __future__ import annotations
import math

def size_position(budget: float, entry_price: float, multiplier: int, commission_per_contract: float) -> tuple[int, float]:
    """contracts = floor(budget / (premium*multiplier + round-trip costs)); never negative/fractional.
    Returns (contracts, estimated_round_trip_costs_per_contract)."""
    if budget <= 0 or entry_price <= 0 or multiplier <= 0:
        return 0, 0.0
    cost = 2 * commission_per_contract
    return max(0, math.floor(budget / (entry_price * multiplier + cost))), cost
