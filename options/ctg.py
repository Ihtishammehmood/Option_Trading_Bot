"""Conservative contract-gain valuation for the v2.7 G09 contract gate."""

import math
from dataclasses import asdict, dataclass
from datetime import datetime

from settings import ET

CONTRACT_MULTIPLIER = 100.0
TRADING_DAYS_PER_YEAR = 252.0


@dataclass(frozen=True)
class CTGResult:
    passed: bool
    reason: str
    expected_gain: float = None
    expected_loss: float = None
    reward_risk: float = None
    breakeven_move: float = None
    expected_move: float = None
    horizon_days: float = None
    stressed_iv: float = None

    def to_dict(self):
        return asdict(self)


def american_option_price(spot, strike, years, volatility, rate, right, dividend_yield=0.0, steps=80):
    """CRR binomial price with early exercise at every node."""
    if spot <= 0 or strike <= 0 or volatility < 0:
        raise ValueError("spot and strike must be positive and volatility non-negative")
    if right not in ("C", "P"):
        raise ValueError("right must be C or P")
    intrinsic = lambda price: max(price - strike, 0.0) if right == "C" else max(strike - price, 0.0)
    if years <= 0 or volatility == 0:
        return intrinsic(spot)
    dt = years / steps
    up = math.exp(volatility * math.sqrt(dt))
    down = 1.0 / up
    growth = math.exp((rate - dividend_yield) * dt)
    probability = (growth - down) / (up - down)
    if not 0.0 <= probability <= 1.0:
        raise ValueError("invalid binomial risk-neutral probability")
    discount = math.exp(-rate * dt)
    values = [intrinsic(spot * up ** j * down ** (steps - j)) for j in range(steps + 1)]
    for level in range(steps - 1, -1, -1):
        values = [
            max(
                intrinsic(spot * up ** j * down ** (level - j)),
                discount * (probability * values[j + 1] + (1.0 - probability) * values[j]),
            )
            for j in range(level + 1)
        ]
    return values[0]


def evaluate_ctg(
    contract,
    plan,
    now,
    horizon_days,
    *,
    adverse_iv_shock=0.10,
    commission_round_trip=1.30,
    risk_free_rate=0.04,
    dividend_yield=0.0,
    min_reward_risk=1.50,
    max_emh_fraction=0.85,
    max_quote_age_seconds=5.0,
):
    """Evaluate target/stop option value and the underlying breakeven move.

    Defaults are engineering assumptions, not client-specified market parameters; expose them in config and audit.
    """
    bid, ask = contract.get("bid"), contract.get("ask")
    quote_ts = contract.get("quote_ts")
    iv = contract.get("iv")
    spot = contract.get("underlying")
    strike = contract.get("strike")
    right = contract.get("right")
    expiration = contract.get("expiration")
    if bid is None or ask is None or bid <= 0 or ask <= bid or not quote_ts:
        return CTGResult(False, "CTG_INVALID_QUOTE")
    if quote_ts.tzinfo is None:
        return CTGResult(False, "CTG_INVALID_QUOTE_TIMESTAMP")
    quote_age = (now - quote_ts.astimezone(now.tzinfo)).total_seconds()
    if quote_age < 0 or quote_age > max_quote_age_seconds:
        return CTGResult(False, "CTG_STALE_QUOTE")
    if iv is None or iv <= 0 or spot is None or spot <= 0 or strike is None or strike <= 0:
        return CTGResult(False, "CTG_MISSING_MARKET_INPUT")
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    try:
        expiry_day = datetime.strptime(expiration, "%Y%m%d").date()
    except (TypeError, ValueError):
        return CTGResult(False, "CTG_INVALID_EXPIRY")
    expiry = datetime.combine(expiry_day, datetime.min.time()).replace(hour=16, tzinfo=ET)
    expiry_years = max(0.0, (expiry - now.astimezone(ET)).total_seconds() / (365.0 * 24 * 3600))
    horizon_days = max(0.0, float(horizon_days))
    horizon_years = min(expiry_years, horizon_days / TRADING_DAYS_PER_YEAR)
    remaining_years = max(0.0, expiry_years - horizon_years)
    if horizon_years <= 0:
        return CTGResult(False, "CTG_INVALID_HORIZON", horizon_days=horizon_days)
    if not 0 <= adverse_iv_shock < 1 or commission_round_trip < 0:
        raise ValueError("invalid CTG shock or commission configuration")
    stressed_iv = max(0.01, float(iv) * (1.0 - adverse_iv_shock))
    spread_fraction = (ask - bid) / ((ask + bid) / 2.0)
    exit_factor = max(0.0, 1.0 - spread_fraction / 2.0)
    fee_per_share = commission_round_trip / CONTRACT_MULTIPLIER
    entry = float(ask)

    def exit_bid_at(price):
        return american_option_price(
            price, float(strike), remaining_years, stressed_iv, risk_free_rate, right, dividend_yield
        ) * exit_factor

    target_exit = exit_bid_at(float(plan["target1"]))
    stop_exit = exit_bid_at(float(plan["invalidation"]))
    expected_gain = target_exit - entry - fee_per_share
    expected_loss = entry - stop_exit + fee_per_share
    ratio = expected_gain / expected_loss if expected_loss > 0 else None
    expected_move = float(spot) * float(iv) * math.sqrt(horizon_years)

    # Find the smallest favorable underlying move that repays the ask, modeled spread, and round-trip fees.
    direction = 1.0 if right == "C" else -1.0
    high_move = max(float(spot) * 0.5, expected_move * 10.0)
    low, high = 0.0, high_move
    target_price = entry + fee_per_share
    if exit_bid_at(max(0.01, spot + direction * high)) < target_price:
        breakeven_move = float("inf")
    else:
        for _ in range(40):
            middle = (low + high) / 2.0
            price = max(0.01, spot + direction * middle)
            if exit_bid_at(price) >= target_price:
                high = middle
            else:
                low = middle
        breakeven_move = high

    if ratio is None or expected_loss <= 0 or expected_gain <= 0:
        passed, reason = False, "CTG_NON_POSITIVE_REWARD_OR_RISK"
    elif ratio < min_reward_risk:
        passed, reason = False, "CTG_REWARD_RISK_BELOW_MINIMUM"
    elif breakeven_move > max_emh_fraction * expected_move:
        passed, reason = False, "CTG_BREAKEVEN_EXCEEDS_EMH"
    else:
        passed, reason = True, "CTG_PASS"
    return CTGResult(
        passed,
        reason,
        expected_gain=expected_gain,
        expected_loss=expected_loss,
        reward_risk=ratio,
        breakeven_move=breakeven_move,
        expected_move=expected_move,
        horizon_days=horizon_days,
        stressed_iv=stressed_iv,
    )
