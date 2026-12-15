from src.core.config import AppConfig

def multiplier(cfg: AppConfig, symbol: str) -> int:
    """Contract multiplier from configuration (the compiled files carry none). Never silently 100 in code."""
    return cfg.specs.multiplier_overrides.get(symbol, cfg.specs.default_multiplier)

def dividend_yield(cfg: AppConfig, symbol: str) -> float:
    return cfg.specs.dividend_yield_overrides.get(symbol, cfg.specs.default_dividend_yield)

def expiry_time(cfg: AppConfig, symbol: str) -> str:
    return cfg.specs.expiry_time_overrides.get(symbol, cfg.specs.expiry_time_et)
