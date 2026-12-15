def commission(contracts: int, per_contract: float) -> float:
    """Per-contract options commission (applied each side)."""
    return abs(contracts) * per_contract
