"""Replay precomputed candidate decisions against timestamped option quotes."""

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple
from zoneinfo import ZoneInfo

from analysis.routing import BUCKETS

NEW_YORK = ZoneInfo("America/New_York")
TIERS = {"ITM", "ATM", "OTM"}


@dataclass(frozen=True)
class ReplayCandidate:
    candidate_id: str
    timestamp: datetime
    symbol: str
    engine: str
    direction: str
    bucket: str
    tier: str
    contract_symbol: str
    expiration: date
    underlying_stop: float
    option_target2: float
    baseline_eligible: bool
    v27_eligible: bool

    def __post_init__(self):
        if not self.candidate_id or not self.symbol or not self.engine or not self.contract_symbol:
            raise ValueError("candidate identity fields must not be empty")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("candidate timestamp must be timezone-aware")
        if self.bucket not in BUCKETS:
            raise ValueError("unsupported expiry bucket: %s" % self.bucket)
        if self.tier not in TIERS:
            raise ValueError("unsupported option tier: %s" % self.tier)
        if self.direction not in ("CALL", "PUT"):
            raise ValueError("direction must be CALL or PUT")
        if not isinstance(self.baseline_eligible, bool) or not isinstance(self.v27_eligible, bool):
            raise ValueError("baseline_eligible and v27_eligible must be booleans")
        if (
            not math.isfinite(self.underlying_stop)
            or not math.isfinite(self.option_target2)
            or self.underlying_stop <= 0
            or self.option_target2 <= 0
        ):
            raise ValueError("underlying stop and option target 2 must be positive")


@dataclass(frozen=True)
class OptionQuoteObservation:
    candidate_id: str
    timestamp: datetime
    provider_quote_time: Optional[datetime]
    bid: Optional[float]
    ask: Optional[float]
    underlying_close: Optional[float]


@dataclass(frozen=True)
class ReplayConfig:
    premium_stop_pct: Dict[str, float]
    round_trip_commission_per_contract: float
    contract_multiplier: float = 100.0
    max_quote_age_seconds: float = 5.0
    spread_caps: Optional[Dict[str, float]] = None

    def __post_init__(self):
        if set(self.premium_stop_pct) != TIERS:
            raise ValueError("premium_stop_pct must define ITM, ATM, and OTM")
        if any(
            not math.isfinite(float(value)) or not 0 < float(value) < 1
            for value in self.premium_stop_pct.values()
        ):
            raise ValueError("premium stop percentages must be fractions between 0 and 1")
        if (
            not math.isfinite(self.round_trip_commission_per_contract)
            or self.round_trip_commission_per_contract < 0
        ):
            raise ValueError("round_trip_commission_per_contract must be non-negative")
        if not math.isfinite(self.contract_multiplier) or self.contract_multiplier <= 0:
            raise ValueError("contract_multiplier must be positive")
        if not math.isfinite(self.max_quote_age_seconds) or self.max_quote_age_seconds <= 0:
            raise ValueError("max_quote_age_seconds must be positive")
        caps = self.spread_caps or {"0DTE": 0.08, "1-Day": 0.15, "1-Week": 0.15, "1-Month": 0.15}
        if set(caps) != set(BUCKETS) or any(
            not math.isfinite(cap) or not 0 < cap <= 1 for cap in caps.values()
        ):
            raise ValueError("spread_caps must define all expiry buckets")
        object.__setattr__(self, "spread_caps", dict(caps))


@dataclass(frozen=True)
class ReplayTrade:
    candidate_id: str
    policy: str
    bucket: str
    tier: str
    entry_time: datetime
    exit_time: Optional[datetime]
    entry_ask: float
    exit_bid: Optional[float]
    return_pct: Optional[float]
    exit_reason: str


@dataclass(frozen=True)
class ReplayResult:
    trades: Tuple[ReplayTrade, ...]
    metrics: dict
    bucket_acceptance: dict
    acceptance_passed: bool

    def to_dict(self):
        return {
            "acceptance_passed": self.acceptance_passed,
            "bucket_acceptance": self.bucket_acceptance,
            "metrics": self.metrics,
            "trades": [
                {
                    **trade.__dict__,
                    "entry_time": trade.entry_time.isoformat(),
                    "exit_time": trade.exit_time.isoformat() if trade.exit_time else None,
                }
                for trade in self.trades
            ],
        }


def _read_jsonl(path):
    rows = []
    with Path(path).open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError("%s:%d is not valid JSON" % (path, line_number)) from exc
    return rows


def load_replay_dataset(candidates_path, observations_path):
    """Load replay inputs from one JSON object per line files."""
    candidates = []
    for row in _read_jsonl(candidates_path):
        row["timestamp"] = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        row["expiration"] = date.fromisoformat(row["expiration"])
        candidates.append(ReplayCandidate(**row))

    observations = []
    for row in _read_jsonl(observations_path):
        row["timestamp"] = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        if row.get("provider_quote_time") is not None:
            row["provider_quote_time"] = datetime.fromisoformat(
                row["provider_quote_time"].replace("Z", "+00:00")
            )
        observations.append(OptionQuoteObservation(**row))
    return tuple(candidates), tuple(observations)


def save_replay_report(path, result):
    with Path(path).open("w", encoding="utf-8", newline="\n") as output:
        json.dump(result.to_dict(), output, indent=2, sort_keys=True)
        output.write("\n")


def _spread_pct(bid, ask):
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid if mid > 0 else None


def _usable_quote(observation, config, bucket):
    if observation.timestamp.tzinfo is None or observation.timestamp.utcoffset() is None:
        return False
    quote_time = observation.provider_quote_time
    if quote_time is None or quote_time.tzinfo is None or quote_time.utcoffset() is None:
        return False
    age = (observation.timestamp - quote_time).total_seconds()
    if age < 0 or age > config.max_quote_age_seconds:
        return False
    bid, ask = observation.bid, observation.ask
    return (
        bid is not None
        and ask is not None
        and math.isfinite(bid)
        and math.isfinite(ask)
        and bid > 0
        and ask > bid
        and _spread_pct(bid, ask) <= config.spread_caps[bucket]
        and observation.underlying_close is not None
        and math.isfinite(observation.underlying_close)
        and observation.underlying_close > 0
    )


def _underlying_stop_hit(candidate, underlying_close):
    if underlying_close is None:
        return False
    if candidate.direction == "CALL":
        return underlying_close <= candidate.underlying_stop
    return underlying_close >= candidate.underlying_stop


def _eod_exit_due(candidate, timestamp):
    local = timestamp.astimezone(NEW_YORK)
    remaining_dte = (candidate.expiration - local.date()).days
    return remaining_dte <= 7 and local.time() >= time(15, 45)


def _simulate(candidate, policy, observations, config):
    valid_quotes = [
        row for row in observations
        if row.candidate_id == candidate.candidate_id
        and row.timestamp >= candidate.timestamp
        and _usable_quote(row, config, candidate.bucket)
    ]
    valid_quotes.sort(key=lambda row: row.timestamp)
    if not valid_quotes:
        return ReplayTrade(
            candidate_id=candidate.candidate_id,
            policy=policy,
            bucket=candidate.bucket,
            tier=candidate.tier,
            entry_time=candidate.timestamp,
            exit_time=None,
            entry_ask=0.0,
            exit_bid=None,
            return_pct=None,
            exit_reason="NO_VALID_ENTRY_QUOTE",
        )

    entry = valid_quotes[0]
    entry_delay = (entry.timestamp - candidate.timestamp).total_seconds()
    if entry_delay > config.max_quote_age_seconds:
        return ReplayTrade(
            candidate_id=candidate.candidate_id,
            policy=policy,
            bucket=candidate.bucket,
            tier=candidate.tier,
            entry_time=candidate.timestamp,
            exit_time=None,
            entry_ask=0.0,
            exit_bid=None,
            return_pct=None,
            exit_reason="NO_VALID_ENTRY_QUOTE",
        )
    entry_price = float(entry.ask)
    if entry_price <= 0:
        raise ValueError("entry ask must be positive")
    stop_bid = entry_price * (1.0 - config.premium_stop_pct[candidate.tier])
    exit_observation = None
    exit_reason = None
    for row in valid_quotes[1:]:
        if _underlying_stop_hit(candidate, row.underlying_close):
            exit_observation, exit_reason = row, "UNDERLYING_STOP"
        elif row.bid <= stop_bid:
            exit_observation, exit_reason = row, "PREMIUM_STOP"
        elif row.bid >= candidate.option_target2:
            exit_observation, exit_reason = row, "T2_HIT"
        elif _eod_exit_due(candidate, row.timestamp):
            exit_observation, exit_reason = row, "EOD_CLOSE_1545_LE_7DTE"
        if exit_observation is not None:
            break
    if candidate.bucket == "0DTE" and exit_reason == "UNDERLYING_STOP":
        exit_reason = "EARLY_0DTE_UNDERLYING_STOP"
    elif candidate.bucket == "0DTE" and exit_reason == "PREMIUM_STOP":
        exit_reason = "EARLY_0DTE_BID_STOP"
    if exit_observation is None:
        return ReplayTrade(
            candidate_id=candidate.candidate_id,
            policy=policy,
            bucket=candidate.bucket,
            tier=candidate.tier,
            entry_time=entry.timestamp,
            exit_time=None,
            entry_ask=entry_price,
            exit_bid=None,
            return_pct=None,
            exit_reason="NO_RULE_BASED_EXIT_IN_DATA",
        )
    exit_bid = float(exit_observation.bid)
    entry_notional = entry_price * config.contract_multiplier
    net_pnl = (
        (exit_bid - entry_price) * config.contract_multiplier
        - config.round_trip_commission_per_contract
    )
    return_pct = net_pnl / entry_notional * 100.0
    return ReplayTrade(
        candidate_id=candidate.candidate_id,
        policy=policy,
        bucket=candidate.bucket,
        tier=candidate.tier,
        entry_time=entry.timestamp,
        exit_time=exit_observation.timestamp,
        entry_ask=entry_price,
        exit_bid=exit_bid,
        return_pct=return_pct,
        exit_reason=exit_reason,
    )


def _summarize(trades):
    complete = [trade for trade in trades if trade.return_pct is not None]
    profitable = sum(trade.return_pct > 0 for trade in complete)
    return {
        "signals": len(trades),
        "completed": len(complete),
        "incomplete": len(trades) - len(complete),
        "profitable_trades": profitable,
        "profitability_pct": profitable / len(complete) * 100.0 if complete else None,
        "average_return_pct": (
            sum(trade.return_pct for trade in complete) / len(complete) if complete else None
        ),
    }


def replay_candidates(
    candidates: Iterable[ReplayCandidate],
    observations: Iterable[OptionQuoteObservation],
    config: ReplayConfig,
):
    """Compare baseline and v2.7 decisions over the same timestamped quote paths.

    Candidate eligibility must be generated by a faithful historical replay of
    the relevant decision logic; this function deliberately does not infer it
    from future prices.
    """
    candidate_rows = tuple(candidates)
    quote_rows = tuple(observations)
    candidate_ids = [candidate.candidate_id for candidate in candidate_rows]
    if len(candidate_ids) != len(set(candidate_ids)):
        raise ValueError("candidate_id values must be unique")
    observation_keys = [(row.candidate_id, row.timestamp) for row in quote_rows]
    if len(observation_keys) != len(set(observation_keys)):
        raise ValueError("observation timestamps must be unique per candidate")
    trades = []
    for candidate in candidate_rows:
        for policy, eligible in (
            ("baseline", candidate.baseline_eligible),
            ("v27", candidate.v27_eligible),
        ):
            if eligible:
                trades.append(_simulate(candidate, policy, quote_rows, config))

    metrics = {}
    bucket_acceptance = {}
    all_buckets_pass = True
    for bucket in BUCKETS:
        baseline = [trade for trade in trades if trade.bucket == bucket and trade.policy == "baseline"]
        v27 = [trade for trade in trades if trade.bucket == bucket and trade.policy == "v27"]
        baseline_summary = _summarize(baseline)
        v27_summary = _summarize(v27)
        metrics[bucket] = {
            "baseline": baseline_summary,
            "v27": v27_summary,
            "tiers": {},
        }
        for tier in sorted(TIERS):
            metrics[bucket]["tiers"][tier] = {
                "baseline": _summarize([trade for trade in baseline if trade.tier == tier]),
                "v27": _summarize([trade for trade in v27 if trade.tier == tier]),
            }
        comparable = (
            baseline_summary["incomplete"] == 0
            and v27_summary["incomplete"] == 0
            and baseline_summary["profitability_pct"] is not None
            and v27_summary["profitability_pct"] is not None
        )
        passed = comparable and (
            v27_summary["signals"] > baseline_summary["signals"]
            and v27_summary["profitability_pct"] > baseline_summary["profitability_pct"]
        )
        bucket_acceptance[bucket] = {
            "comparable": comparable,
            "passed": passed,
            "reason": None if passed else "BUCKET_ACCEPTANCE_NOT_DEMONSTRATED",
        }
        all_buckets_pass = all_buckets_pass and passed

    return ReplayResult(
        trades=tuple(trades),
        metrics=metrics,
        bucket_acceptance=bucket_acceptance,
        acceptance_passed=all_buckets_pass,
    )
