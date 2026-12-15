import pandas as pd
from src.core.config import load_config
from src.risk.risk_engine import PortfolioRisk, size_position, underlying_invalidation, premium_targets

R = load_config().risk
T = pd.Timestamp("2025-03-03 10:00")

def test_sizing_floor_and_costs():
    n, cost = size_position(500, 2.00, 100, 0.65)
    assert n == 2 and cost == 1.3              # 500/(200+1.3)=2.48
    assert size_position(500, 5.00, 100, 0.65)[0] == 0 and size_position(0, 1, 100, 0.65)[0] == 0
    assert size_position(1000, 2.00, 100, 0.65)[0] == 4 and size_position(1000, 2.00, 50, 0.65)[0] == 9
    assert size_position(1000, 2.00, 50, 0.65)[0] * (2 * 50 + 1.3) <= 1000

def test_stops_and_targets():
    assert underlying_invalidation("BULLISH", 100, 2, .5) == 99 and underlying_invalidation("BEARISH", 100, 2, .5) == 101
    t1, t2 = premium_targets(2.0, .30, 1.5, 2.5)
    assert abs(t1 - 2.9) < 1e-9 and abs(t2 - 3.5) < 1e-9

def test_position_limits_and_groups():
    p = PortfolioRisk(R, 100000); p.on_bar(T, 100000)
    ok, why, b = p.check_entry(T, "NVDA", 100000); assert ok and b == 500
    p.register_open("1", "NVDA", 500)
    assert p.check_entry(T, "NVDA", 100000)[1] == "max_positions_per_underlying"
    assert p.check_entry(T, "AMD", 100000)[1].startswith("correlated_group_limit")   # semis treated as one risk
    assert p.check_entry(T, "AAPL", 100000)[0]
    for i, s in enumerate(["AAPL", "TSLA"]): p.register_open(f"x{i}", s, 500)
    assert p.check_entry(T, "CRM", 100000)[1] == "max_simultaneous_positions"

def test_open_risk_cap_reduces_budget():
    p = PortfolioRisk(R, 100000); p.on_bar(T, 100000)
    p.register_open("a", "AAPL", 1700); p.register_open("b", "TSLA", 100)       # 1800 of 2000 cap
    ok, _, b = p.check_entry(T, "CRM", 100000); assert ok and b == 200

def test_daily_weekly_lockouts_block_new_but_not_existing():
    p = PortfolioRisk(R, 100000); p.on_bar(T, 100000); p.register_open("a", "AAPL", 500)
    p.on_bar(T + pd.Timedelta(hours=1), 98400)
    assert p.check_entry(T, "CRM", 98400)[1] == "daily_loss_lockout" and "a" in p.open
    p.on_bar(T + pd.Timedelta(days=1), 98400)                                  # next day unlocks daily
    assert p.check_entry(T, "CRM", 98400)[0]
    p.on_bar(T + pd.Timedelta(days=1, hours=1), 96900)
    assert p.check_entry(T, "CRM", 96900)[1] in ("daily_loss_lockout", "weekly_loss_lockout")
    assert any(e["event_type"] == "WEEKLY_LOSS_LOCKOUT" for e in p.events)

def test_consecutive_loss_cooldown_and_drawdown_halt():
    p = PortfolioRisk(R, 100000); p.on_bar(T, 100000)
    for i in range(3): p.register_open(str(i), "AAPL", 1); p.register_close(T, str(i), -10)
    assert p.check_entry(T + pd.Timedelta(minutes=30), "AAPL", 100000)[1] == "consecutive_loss_cooldown"
    assert p.check_entry(T + pd.Timedelta(minutes=61), "AAPL", 100000)[0]
    p.on_bar(T + pd.Timedelta(days=20), 80000)
    assert p.halted and p.check_entry(T + pd.Timedelta(days=20), "AAPL", 80000)[1] == "max_drawdown_halt"
