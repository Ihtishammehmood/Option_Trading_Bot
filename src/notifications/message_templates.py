"""Message templates (configurable via YAML) + safe rendering. All values come from real calculations; missing => UNAVAILABLE."""
from __future__ import annotations
import html
import math
from pathlib import Path
import yaml

UNAVAILABLE = "UNAVAILABLE"
TELEGRAM_LIMIT = 4096

DEFAULT_TEMPLATES = {
"signal": """🚨 OPTIONS TRADING SIGNAL 🚨

Underlying: {symbol}
Direction: {direction}
Signal: {signal_type}
Strategy Version: {strategy_version}

━━━━━━━━━━━━━━━━
OPTION CONTRACT
━━━━━━━━━━━━━━━━

Contract: {contract_id}
Expiration: {expiration}
Strike: {strike}
Delta: {delta}
Gamma: {gamma}
Theta: {theta}
Vega: {vega}
Implied Volatility: {iv}
Greeks Source: {greeks_source}
Bid / Ask: {option_bid} / {option_ask}  (spread {spread_pct})
Open Interest: {open_interest}   Volume: {volume}
Ex-Dividend Before Expiry: {ex_dividend}

━━━━━━━━━━━━━━━━
MARKET INFORMATION
━━━━━━━━━━━━━━━━

Underlying Price: {underlying_price}
EMA 9: {ema9}
EMA 21: {ema21}
EMA 50: {ema50}
VWAP: {vwap}
RSI 14: {rsi}
ADX 14: {adx}
ATR 14: {atr}
RVOL: {rvol}

Market Regime: {regime}
Breakout Level: {breakout_level} ({entry_type})

━━━━━━━━━━━━━━━━
TRADE PLAN
━━━━━━━━━━━━━━━━

Option Entry Reference: {option_ask}
Underlying Stop-Loss: {underlying_stop_loss}
Stop-Loss: {premium_stop_loss}
Initial Risk (R): {initial_risk}
TP1: {tp1} (+1R)
TP2: {tp2} (+1.5R)
TP3: {tp3} (+2R)
TP4: {tp4} (+3R)
DTE Profile: {dte_profile}
Stop Status: {stop_calculation_status} ({stop_calculation_method})

━━━━━━━━━━━━━━━━
RISK MANAGEMENT
━━━━━━━━━━━━━━━━

Account Equity (configured): {account_equity}
Risk Budget: {risk_budget}
Suggested Quantity: {quantity}
Maximum Premium Exposure: {max_premium}
Estimated Costs: {est_costs}
Exposure Basis: {exposure_basis}

━━━━━━━━━━━━━━━━
VALIDATION
━━━━━━━━━━━━━━━━

Market Regime: {v_regime}
Equity Trend: {v_trend}
Momentum: {v_momentum}
Breakout: {v_breakout}
Option Liquidity: {v_liquidity}
Risk Validation: {v_risk}
Quote Freshness: {v_quotes}
Event Check: {v_events}

Signal ID: {signal_id}
Signal Timestamp: {signal_ts}
Signal Expiration: {expires_at}

⚠️ SIGNAL ONLY — NOT AN EXECUTED ORDER.""",
"invalidated": "⛔ SIGNAL INVALIDATED\n\nSignal ID: {signal_id}\n{symbol} {signal_type} {contract_id}\nReason: {reason}\nTime: {ts}\n\nThis alert is no longer valid. (Signal only — no order was placed.)",
"expired": "⌛ SIGNAL EXPIRED\n\nSignal ID: {signal_id}\n{symbol} {signal_type} {contract_id}\nTime: {ts}\n\nThe validity window ended. (Signal only — no order was placed.)",
"level_event": "📍 PRICE LEVEL OBSERVED (not an executed trade)\n\nSignal ID: {signal_id}\n{symbol} {signal_type} {contract_id}\nEvent: {event}\nObserved: {detail}\nTime: {ts}\n\nThis is a market observation only. The bot does not trade; nothing was bought or sold.",
"system": "{icon} {title}\n\n{body}\nTime: {ts}",
"daily_summary": "📊 DAILY SUMMARY {date}\n\nSignals generated: {generated}\nDelivered: {delivered}\nInvalidated: {invalidated}\nExpired: {expired}\nRejected opportunities (logged): {rejected}\n\nSignals are alerts only; no orders were placed.",
}


class _Safe(dict):
    def __missing__(self, k):
        return UNAVAILABLE


def fmt(x, nd: int = 2, pct: bool = False, money: bool = False) -> str:
    """Format numbers; None/NaN/inf => UNAVAILABLE (never invent a value)."""
    if x is None or isinstance(x, str) and x == "":
        return UNAVAILABLE
    if isinstance(x, str):
        return x
    try:
        if math.isnan(x) or math.isinf(x):
            return UNAVAILABLE
    except TypeError:
        return str(x)
    if pct:
        return f"{100 * x:.{nd}f}%"
    return f"${x:,.{nd}f}" if money else f"{x:,.{nd}f}"


def load_templates(path: str | None) -> dict:
    t = dict(DEFAULT_TEMPLATES)
    if path and Path(path).exists():
        t.update(yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {})
    return t


def render(template: str, ctx: dict) -> str:
    """HTML-escape every VALUE (not the template) so Telegram parse_mode=HTML cannot break on <, >, &."""
    safe = _Safe({k: html.escape(str(v)) if v is not None else UNAVAILABLE for k, v in ctx.items()})
    return template.format_map(safe)


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split on line boundaries so every part is <= limit characters."""
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:                       # pathological single line
            if cur: parts.append(cur); cur = ""
            parts.append(line[:limit]); line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur); cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur: parts.append(cur)
    return parts


def signal_context(p: dict) -> dict:
    """Map a stored signal payload to display strings."""
    v = p.get("validations", {})
    def vs(k): return v.get(k, UNAVAILABLE)
    return dict(
        symbol=p["symbol"], direction=p["direction"], signal_type=p["signal_type"], strategy_version=p["strategy_version"],
        contract_id=p["contract_id"], expiration=str(p["expiration"])[:10], strike=fmt(p.get("strike"), 2),
        delta=fmt(p.get("delta"), 3), gamma=fmt(p.get("gamma"), 4), theta=fmt(p.get("theta"), 3), vega=fmt(p.get("vega"), 3),
        iv=fmt(p.get("iv"), 1, pct=True), greeks_source=p.get("greeks_source", UNAVAILABLE),
        option_bid=fmt(p.get("option_bid"), 2, money=True), option_ask=fmt(p.get("option_ask"), 2, money=True),
        spread_pct=fmt(p.get("spread_pct"), 1, pct=True), open_interest=fmt(p.get("open_interest"), 0), volume=fmt(p.get("volume"), 0),
        underlying_price=fmt(p.get("underlying_price"), 2, money=True), ema9=fmt(p.get("ema9")), ema21=fmt(p.get("ema21")),
        ema50=fmt(p.get("ema50")), vwap=fmt(p.get("vwap")), rsi=fmt(p.get("rsi"), 1), adx=fmt(p.get("adx"), 1), atr=fmt(p.get("atr"), 3),
        rvol=fmt(p.get("rvol"), 2), regime=p.get("regime", UNAVAILABLE), breakout_level=fmt(p.get("breakout_level"), 2, money=True),
        entry_type=p.get("entry_type", UNAVAILABLE), underlying_invalidation=fmt(p.get("underlying_invalidation"), 2, money=True),
        option_stop=fmt(p.get("option_stop"), 2, money=True), t1=fmt(p.get("t1"), 2, money=True), t2=fmt(p.get("t2"), 2, money=True),
        underlying_stop_loss=fmt(p.get("underlying_stop_loss"), 2, money=True),
        premium_stop_loss=fmt(p.get("premium_stop_loss", p.get("option_stop")), 2, money=True),
        initial_risk=fmt(p.get("initial_risk"), 2, money=True),
        tp1=fmt(p.get("tp1", p.get("t1")), 2, money=True),
        tp2=fmt(p.get("tp2", p.get("t2")), 2, money=True),
        tp3=fmt(p.get("tp3"), 2, money=True),
        tp4=fmt(p.get("tp4"), 2, money=True),
        dte_profile=p.get("dte_profile", UNAVAILABLE),
        stop_calculation_status=p.get("stop_calculation_status", UNAVAILABLE),
        stop_calculation_method=p.get("stop_calculation_method", UNAVAILABLE),
        account_equity=fmt(p.get("account_equity"), 0, money=True), risk_budget=fmt(p.get("risk_budget"), 2, money=True),
        quantity=fmt(p.get("quantity"), 0), max_premium=fmt(p.get("max_premium"), 2, money=True), est_costs=fmt(p.get("est_costs"), 2, money=True), exposure_basis=p.get("exposure_basis", UNAVAILABLE),
        v_regime=vs("regime"), v_trend=vs("trend"), v_momentum=vs("momentum"), v_breakout=vs("breakout"), v_liquidity=vs("liquidity"),
        v_risk=vs("risk"), v_quotes=vs("quotes"), v_events=vs("events"), ex_dividend=p.get("ex_dividend", UNAVAILABLE), signal_id=p["signal_id"], signal_ts=p.get("signal_ts", UNAVAILABLE),
        expires_at=p.get("expires_at", UNAVAILABLE))
