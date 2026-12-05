"""Expiry-bucket bias routing for the WSO v2.7 pre-alert stage."""

from dataclasses import asdict, dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
BUCKETS = ("0DTE", "1-Day", "1-Week", "1-Month")
BUCKET_DTE_RANGES = {
    "0DTE": (0, 0),
    "1-Day": (1, 1),
    "1-Week": (3, 7),
    "1-Month": (20, 35),
}
DIRECTION_STATES = {"CALL": "BULLISH", "PUT": "BEARISH", "LONG": "BULLISH", "SHORT": "BEARISH"}


def bucket_for_dte(dte):
    """Map only the four DTE ranges explicitly defined for v2.7."""
    return next((bucket for bucket, (minimum, maximum) in BUCKET_DTE_RANGES.items()
                 if minimum <= dte <= maximum), None)


def route_contract(router, biases, direction, dte, entry_mode, **kwargs):
    """Route a contract using its actual DTE, rejecting DTE values outside the spec buckets."""
    bucket = bucket_for_dte(dte)
    if bucket is None:
        return RouteDecision(
            "UNMAPPED",
            "BLOCK",
            "UNSUPPORTED_EXPIRY_DTE",
            "GRP_A" if dte in (0, 1) else "GRP_B",
            direction,
            detail="DTE %s is outside the four specified v2.7 expiry buckets" % dte,
        )
    return router.route(biases, direction, bucket, entry_mode, **kwargs)


@dataclass(frozen=True)
class RouteDecision:
    bucket: str
    status: str
    reason: str
    group: str
    direction: str
    override_applied: str = None
    one_hour_context: str = None
    one_hour_decision: str = "INFO_ONLY"
    score_floor_applied: float = None
    detail: str = None

    def to_dict(self):
        return asdict(self)


class BiasRouter:
    """Apply v2.7 bias rules independently to all four expiry buckets.

    Neutral-1D score floors and the E3 exception floor are provisional,
    configuration-backed values pending client confirmation.
    """

    def __init__(
        self,
        neutral_daily_score_floors,
        e3_1day_min_score,
        zero_dte_cutoff,
        require_5m_on_15m_confirm=False,
    ):
        self.neutral_daily_score_floors = {
            str(regime).upper(): float(score)
            for regime, score in neutral_daily_score_floors.items()
        }
        if not self.neutral_daily_score_floors or any(
            not 0 <= score <= 100 for score in self.neutral_daily_score_floors.values()
        ):
            raise ValueError("neutral daily score floors must be between 0 and 100")
        self.e3_1day_min_score = float(e3_1day_min_score)
        if not 0 <= self.e3_1day_min_score <= 100:
            raise ValueError("e3_1day_min_score must be between 0 and 100")
        if not isinstance(zero_dte_cutoff, time) or zero_dte_cutoff.tzinfo is not None:
            raise ValueError("zero_dte_cutoff must be a timezone-naive datetime.time")
        self.zero_dte_cutoff = zero_dte_cutoff
        self.require_5m_on_15m_confirm = bool(require_5m_on_15m_confirm)

    @classmethod
    def from_config(cls, cfg):
        """Build the router from the explicit v2.7 configuration section."""
        try:
            cutoff = datetime.strptime(cfg.str("v27_routing", "zero_dte_cutoff"), "%H:%M").time()
        except ValueError as exc:
            raise ValueError("[v27_routing] zero_dte_cutoff must use HH:MM") from exc
        return cls(
            neutral_daily_score_floors={
                "TREND": cfg.float("v27_routing", "neutral_1d_trend_expansion_score"),
                "EXPANSION": cfg.float("v27_routing", "neutral_1d_trend_expansion_score"),
                "RANGE": cfg.float("v27_routing", "neutral_1d_range_event_score"),
                "EVENT": cfg.float("v27_routing", "neutral_1d_range_event_score"),
            },
            e3_1day_min_score=cfg.float("v27_routing", "e3_1day_reversal_min_score"),
            zero_dte_cutoff=cutoff,
            require_5m_on_15m_confirm=cfg.bool("v27_routing", "require_5m_on_15m_confirm"),
        )

    @staticmethod
    def _state(biases, timeframe):
        result = biases.get(timeframe)
        if result is None:
            return None, "DATA_UNAVAILABLE"
        if isinstance(result, dict):
            return result.get("state"), result.get("reason")
        return getattr(result, "state", None), getattr(result, "reason", None)

    @staticmethod
    def _score_regime(regime):
        label = getattr(regime, "label", regime)
        if label is None:
            return None
        normalized = str(label).upper()
        if normalized in ("TREND", "TREND_UP", "TREND_DOWN", "EXPANSION"):
            return "TREND" if normalized.startswith("TREND") else "EXPANSION"
        if normalized in ("RANGE", "EVENT"):
            return normalized
        return None

    @staticmethod
    def _watch(bucket, group, direction, reason, one_hour_context, detail=None):
        return RouteDecision(
            bucket,
            "WATCH",
            reason,
            group,
            direction,
            one_hour_context=one_hour_context,
            detail=detail,
        )

    def _alignment(self, biases, timeframe, bucket, group, direction, one_hour_context,
                   opposing_reason, neutral_reason="NEUTRAL_MANDATORY_BIAS"):
        state, data_reason = self._state(biases, timeframe)
        if state is None:
            return self._watch(bucket, group, direction, data_reason or "DATA_UNAVAILABLE", one_hour_context)
        if state == DIRECTION_STATES[direction]:
            return None
        if state == "NEUTRAL":
            is_fallback = data_reason and data_reason.startswith("FALLBACK_")
            reason = data_reason if is_fallback else neutral_reason
            detail = None if is_fallback else "neutral %s bias" % timeframe
            return self._watch(bucket, group, direction, reason, one_hour_context, detail)
        if state not in ("BULLISH", "BEARISH"):
            return self._watch(bucket, group, direction, data_reason or "DATA_UNAVAILABLE", one_hour_context)
        return self._watch(bucket, group, direction, opposing_reason, one_hour_context)

    def _daily_alignment(self, biases, bucket, group, direction, score, regime, one_hour_context):
        state, data_reason = self._state(biases, "1D")
        if state is None:
            return self._watch(bucket, group, direction, data_reason or "DATA_UNAVAILABLE", one_hour_context)
        if state == DIRECTION_STATES[direction]:
            return None
        if state != "NEUTRAL":
            return self._watch(bucket, group, direction, "CONFLICT_1D_BIAS", one_hour_context)
        if data_reason and data_reason.startswith("FALLBACK_"):
            return self._watch(bucket, group, direction, data_reason, one_hour_context)
        regime_key = self._score_regime(regime)
        score_floor = self.neutral_daily_score_floors.get(regime_key)
        if score_floor is None:
            return self._watch(bucket, group, direction, "NEUTRAL_1D_SCORE_CUTOFF_UNRESOLVED",
                               one_hour_context)
        if score is None or score < score_floor:
            return RouteDecision(
                bucket,
                "WATCH",
                "NEUTRAL_1D_SCORE_BELOW_CUTOFF",
                group,
                direction,
                one_hour_context=one_hour_context,
                score_floor_applied=score_floor,
            )
        return None

    def route(
        self,
        biases,
        direction,
        bucket,
        entry_mode,
        score=None,
        regime=None,
        now=None,
        engine=None,
        contract_gates_passed=False,
    ):
        if direction not in DIRECTION_STATES:
            raise ValueError("direction must be CALL, PUT, LONG, or SHORT")
        if bucket not in BUCKETS:
            raise ValueError("unsupported expiry bucket: %s" % bucket)
        if entry_mode not in ("early_5m", "confirmed_15m"):
            raise ValueError("entry_mode must be early_5m or confirmed_15m")
        if bucket in ("1-Week", "1-Month") and entry_mode != "confirmed_15m":
            group = "GRP_B"
            direction = "CALL" if direction in ("CALL", "LONG") else "PUT"
            return self._watch(bucket, group, direction, "UNSUPPORTED_ENTRY_MODE_FOR_BUCKET", None)
        direction = "CALL" if direction in ("CALL", "LONG") else "PUT"
        one_hour, _reason = self._state(biases, "1H")
        one_hour_context = one_hour or "DATA_UNAVAILABLE"
        group = "GRP_A" if bucket in ("0DTE", "1-Day") else "GRP_B"

        if bucket == "0DTE":
            if now is None:
                raise ValueError("now is required to enforce the 0DTE cutoff")
            if now.tzinfo is None:
                raise ValueError("now must be timezone-aware")
            local = now.astimezone(NEW_YORK)
            local_time = (local.hour, local.minute, local.second, local.microsecond)
            cutoff_time = (
                self.zero_dte_cutoff.hour,
                self.zero_dte_cutoff.minute,
                self.zero_dte_cutoff.second,
                self.zero_dte_cutoff.microsecond,
            )
            if local_time > cutoff_time:
                return RouteDecision(bucket, "BLOCK", "CUTOFF_0DTE_1430", group, direction,
                                     one_hour_context=one_hour_context)

        if bucket in ("0DTE", "1-Day"):
            decision = self._alignment(
                biases, "15m", bucket, group, direction, one_hour_context,
                "CONFLICT_INTRADAY_BIAS", "CONFLICT_INTRADAY_BIAS",
            )
            if decision:
                return decision

        if bucket == "0DTE" or (bucket == "1-Day" and (
                entry_mode == "early_5m" or self.require_5m_on_15m_confirm)):
            reason = "CONFLICT_5M_BIAS" if bucket == "0DTE" and entry_mode == "confirmed_15m" \
                else "CONFLICT_INTRADAY_BIAS"
            decision = self._alignment(
                biases, "5m", bucket, group, direction, one_hour_context,
                reason if reason == "CONFLICT_5M_BIAS" else "CONFLICT_INTRADAY_BIAS",
                "CONFLICT_INTRADAY_BIAS",
            )
            if decision:
                return decision

        if bucket in ("0DTE", "1-Day"):
            decision = self._daily_alignment(
                biases, bucket, group, direction, score, regime, one_hour_context
            )
            if decision and decision.reason == "CONFLICT_1D_BIAS" and bucket == "1-Day" and engine == "E3":
                fifteen_state, _ = self._state(biases, "15m")
                if (
                    fifteen_state == DIRECTION_STATES[direction]
                    and score is not None
                    and score >= self.e3_1day_min_score
                    and contract_gates_passed
                ):
                    return RouteDecision(
                        bucket,
                        "ALLOW",
                        "E3_1D_REVERSAL_EXCEPTION",
                        group,
                        direction,
                        override_applied="E3_1D_REVERSAL_EXCEPTION",
                        one_hour_context=one_hour_context,
                        score_floor_applied=self.e3_1day_min_score,
                    )
            if decision:
                return decision

        elif bucket == "1-Week":
            decision = self._alignment(
                biases, "1W", bucket, group, direction, one_hour_context,
                "CONFLICT_HTF_BIAS", "CONFLICT_HTF_BIAS",
            )
            if decision:
                return decision
            decision = self._daily_alignment(
                biases, bucket, group, direction, score, regime, one_hour_context
            )
            if decision:
                decision = RouteDecision(bucket, "WATCH", "CONFLICT_HTF_BIAS" if decision.reason ==
                                         "CONFLICT_1D_BIAS" else decision.reason, group, direction,
                                         one_hour_context=one_hour_context)
                return decision

        else:
            one_week = self._alignment(
                biases, "1W", bucket, group, direction, one_hour_context,
                "CONFLICT_HTF_BIAS", "CONFLICT_HTF_BIAS",
            )
            if one_week:
                return one_week
            one_month_state, month_reason = self._state(biases, "1M")
            if one_month_state == DIRECTION_STATES[direction]:
                weekly_state, weekly_reason = self._state(biases, "1W")
                if weekly_state != DIRECTION_STATES[direction]:
                    return self._watch(
                        bucket,
                        group,
                        direction,
                        "CONFLICT_HTF_BIAS",
                        one_hour_context,
                        weekly_reason or "1M alignment also requires aligned 1W bias",
                    )
            elif one_month_state is None:
                return self._watch(bucket, group, direction, month_reason or "DATA_UNAVAILABLE",
                                   one_hour_context)
            elif one_month_state == "NEUTRAL":
                daily_state, daily_reason = self._state(biases, "1D")
                if daily_state == DIRECTION_STATES[direction]:
                    pass
                elif daily_state is None:
                    return self._watch(bucket, group, direction, daily_reason or "DATA_UNAVAILABLE",
                                       one_hour_context)
                else:
                    return self._watch(bucket, group, direction, "CONFLICT_HTF_BIAS", one_hour_context,
                                       "neutral 1M exception requires aligned 1W and 1D")
            elif one_month_state in ("BULLISH", "BEARISH"):
                return self._watch(bucket, group, direction, "CONFLICT_HTF_BIAS", one_hour_context)
            else:
                return self._watch(bucket, group, direction, month_reason or "DATA_UNAVAILABLE",
                                   one_hour_context)

        return RouteDecision(
            bucket,
            "ALLOW",
            "BIAS_ALIGNED",
            group,
            direction,
            one_hour_context=one_hour_context,
            score_floor_applied=(
                self.neutral_daily_score_floors.get(self._score_regime(regime))
                if self._state(biases, "1D")[0] == "NEUTRAL"
                else None
            ),
        )

    def route_all(self, biases, direction, entry_mode, **kwargs):
        """Evaluate every bucket independently so one horizon group's conflict cannot suppress the other."""
        return {
            bucket: self.route(biases, direction, bucket, entry_mode, **kwargs)
            for bucket in BUCKETS
        }


def build_route_audit(router, biases, direction, entry_mode, **kwargs):
    """Build the full bias and per-bucket route snapshot persisted with a candidate."""
    routes = router.route_all(biases, direction, entry_mode, **kwargs)
    bias_snapshot = {}
    for timeframe, result in biases.items():
        if isinstance(result, dict):
            bias_snapshot[timeframe] = dict(result)
        else:
            bias_snapshot[timeframe] = result.to_dict()
    return {
        "biases": bias_snapshot,
        "routes": {bucket: decision.to_dict() for bucket, decision in routes.items()},
    }
