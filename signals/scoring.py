"""The 100-point score: NINE axes with the weights of the strategy file, each split between its inputs by the
sub-weights in bot.cfg, then the conflict, event and spread penalties. The score measures how well the rules were
met, not the probability of profit. Sector agreement and Gamma Flip are not doable at this stage; their axes keep full
weight on the remaining inputs.

The tenth axis, `iv`, was removed on 2026-11-07 (Phase 2, decision C) together with the IV-Rank penalty. It had
already been set to zero weight in 2.3, where October's trades showed its points going with WORSE results
(-11.6 net points, 95% interval -24.9 to -1.3), so removing it changes no score by a single point.

Worth knowing what else went with it: the axis also carried delta, theta and vega suitability, not only IV
Rank. Those are still ENFORCED - the contract gates reject a contract outside its trade type's delta band or
over its theta limit (options/gates.py, [selection] max_theta_pct) - they are simply no longer scored. IV Rank
itself is still measured and still shown in the alert details; what is gone is its influence on the score and
its power to reject."""

import logging
from dataclasses import dataclass, field

from analysis.indicators import last
from options.chain import spread_pct

logger = logging.getLogger("scoring")


@dataclass
class ScoreResult:
    total: float
    grade: str
    axes: dict
    penalties: list = field(default_factory=list)


def _clip(value):
    return max(0.0, min(1.0, value))


class Scorer:
    def __init__(self, cfg, selector):
        s = cfg.section("scoring")
        self.w = {k[2:]: float(v) for k, v in s.items() if k.startswith("w_")}
        self.legacy_sub = {k[7:]: float(v) for k, v in s.items() if k.startswith("legacy_")}
        self.sub = {k: float(v) for k, v in s.items()
                    if not k.startswith(("w_", "penalty_", "legacy_"))}
        self.pen = {k[8:]: float(v) for k, v in s.items() if k.startswith("penalty_")}
        total = sum(self.w.values())
        if abs(total - 100.0) > 1e-6:
            raise ValueError("[scoring] weights must sum to 100, got %.1f" % total)
        g = cfg.section("grades")
        self.grades = [("A+", float(g["a_plus"])), ("A", float(g["a"])), ("B+", float(g["b_plus"])),
                       ("B", float(g["b"])), ("C", float(g["c"]))]
        self.min_oi = cfg.float("gates", "min_open_interest")
        self.spread_exc = cfg.float("gates", "spread_excellent")
        self.spread_max = cfg.float("gates", "spread_max")
        self.flow_p = {k: float(v) for k, v in cfg.section("flow").items()
                       if k not in ("sweep_iso_codes", "exclude_conditions")}
        self.selector = selector
        self.flow_as_bonus = cfg.bool("engines", "flow_as_bonus")
        self.confirm_tf = cfg.str("trigger", "confirm_tf")
        self.setup_conflict = cfg.bool("engines", "setup_conflict_penalty")

    def grade(self, total):
        for name, threshold in self.grades:
            if total >= threshold:
                return name
        return "AVOID"

    @staticmethod
    def _normalized_score(weighted_values):
        weight_total = sum(weight for weight, _value in weighted_values)
        if weight_total <= 0:
            return 0.0
        return sum(weight * value for weight, value in weighted_values) / weight_total

    def score(self, ctx, setup, dres, regime, contract, trade_type, flow, confirm_ok, event_near):
        sign = 1 if setup.direction == "CALL" else -1
        sub = self.sub
        axes = {}

        # 1. Trend and relative strength
        d = ctx.d
        s50, s200 = last(d.sma50), last(d.sma200)
        daily_bias = ctx.biases.get("1D")
        daily_state = getattr(daily_bias, "state", None)
        if isinstance(daily_bias, dict):
            daily_state = daily_bias.get("state")
        daily_align = (1.0 if daily_state == ("BULLISH" if sign > 0 else "BEARISH")
                       else 0.5 if daily_state == "NEUTRAL" else 0.0)
        structure = 1.0 if (s50 and s200 and sign * (s50 - s200) > 0) else 0.0
        rs = 1.0 if any(det.fid == 1 and det.direction == setup.direction for det in setup.context) else 0.0
        if not rs and ctx.info.kind != "STK":
            rs = 0.5
        trend = max(
            self._normalized_score([
                (sub["trend_daily"], daily_align),
                (sub["trend_structure"], structure),
                (sub["trend_rs"], rs),
            ]),
            self._normalized_score([
                (sub["trend_daily_support"], daily_align),
                (sub["trend_structure"], structure),
                (sub["trend_rs"], rs),
            ]),
        )
        axes["trend"] = (trend * self.w["trend"], "1D bias %.1f, 50/200 %.0f, RS %.1f" % (
            daily_align, structure, rs))

        # 2. Technical setup (one consolidated setup, capped)
        confluence = _clip((len(setup.engines) - 1) / 2.0)
        # setup.score already holds the strongest detection plus the engine bonus (capped at 1.0), so a single strong
        # setup can reach the full 15 points (file: one setup score capped at 15, no duplicate counting)
        setup_pts = max(sub["setup_best"] * setup.score + sub["setup_confluence"] * confluence, setup.score)
        axes["setup"] = (setup_pts * self.w["setup"], "%s (%s)" % (setup.primary.name, ", ".join(sorted(setup.engines))))

        # 3. Price trigger. VWAP is excluded from all production scoring.
        candle = 0.0
        if len(ctx.m15):
            row = ctx.m15.iloc[-1]
            rng = row["high"] - row["low"]
            if rng > 0:
                pos = (row["close"] - row["low"]) / rng
                candle = 1.0 if (pos >= 0.66 if sign > 0 else pos <= 0.34) else (0.5 if 0.34 < pos < 0.66 else 0.0)
        trigger = self._normalized_score([
            (sub["trigger_close"], 1.0 if confirm_ok else 0.0),
            (sub["trigger_candle"], candle),
        ])
        axes["trigger"] = (trigger * self.w["trigger"], "%s close %s, candle %.1f" % (
            self.confirm_tf, "confirmed" if confirm_ok else "pending", candle))

        # 4. Volume
        rvol = ctx.rvol if ctx.rvol is not None else 0.0
        vol_vote = dres.axes.get("volume", (0, ""))[0]
        rvol_part = _clip(rvol / sub["rvol_full"]) if vol_vote == sign else (0.3 * _clip(rvol / sub["rvol_full"]))
        # both files: volume ABOVE average supports the move, so from 1.0x (not only from the gate's 1.2x) without the
        # 0.3 cut when the price moves the signal's way since yesterday's close or since today's open (original p.9:
        # "Current bar/session volume above average and supporting the rise")
        prev_close = float(ctx.daily["close"].iloc[-1]) if len(ctx.daily) else None
        day_open = ctx.forming_daily["open"] if ctx.forming_daily else None
        moving_with = bool(ctx.price) and any(ref and sign * (ctx.price - ref) > 0 for ref in (prev_close, day_open))
        if vol_vote != sign and rvol >= 1.0 and moving_with:
            rvol_part = _clip(rvol / sub["rvol_full"])
        # 5-minute volume of the symbol, or of its proxy when it has no traded volume (SPX uses SPY), against the
        # usual volume at the same time of day
        continuity = ctx.vol_continuity if ctx.vol_continuity is not None else 0.0
        volume = sub["volume_rvol"] * rvol_part + sub["volume_continuity"] * continuity
        axes["volume"] = (volume * self.w["volume"], "relative volume %.1fx, continuity %.2f" % (rvol, continuity))

        # 5. Options flow (trade side)
        fp = self.flow_p
        side = 0.0
        if flow.side_share is not None and flow.bias == sign:
            side = _clip((flow.side_share - 0.5) / 0.5)
        elif flow.side_share is not None and not flow.conflict:
            side = 0.3 * _clip((flow.side_share - 0.5) / 0.5)
        sweeps = _clip(flow.sweeps / 3.0)
        trades = _clip(flow.trades / 50.0)
        premium = _clip(flow.side_premium / (4.0 * fp["min_premium_usd"]))
        flow_pts = (sub["flow_side"] * side + sub["flow_sweeps"] * sweeps + sub["flow_trades"] * trades +
                    sub["flow_premium"] * premium)
        axes["flow"] = (flow_pts * self.w["flow"], "; ".join(flow.notes) or "no trade data")

        # 6. Unusual activity
        voloi = _clip(flow.voloi_contracts / 5.0)
        expansion = 0.0
        if flow.vol_vs_avg is not None:
            expansion = _clip((flow.vol_vs_avg - 1.0) / max(0.1, fp["doubled_vs_avg"] - 1.0))
        multistrike = _clip(flow.multistrike / max(1.0, fp["multi_strike_min"]))
        unusual = (sub["unusual_voloi"] * voloi + sub["unusual_expansion"] * expansion +
                   sub["unusual_multistrike"] * multistrike)
        axes["unusual"] = (unusual * self.w["unusual"], "vol/OI contracts %d, volume %sx avg, strikes run %d" % (
            flow.voloi_contracts, ("%.1f" % flow.vol_vs_avg) if flow.vol_vs_avg is not None else "n/a",
            flow.multistrike))

        # 8. Contract liquidity
        sp = spread_pct(contract) or 1.0
        spread_fit = 1.0 if sp <= self.spread_exc else (0.6 if sp <= self.spread_max else 0.2)
        # full OI and volume points at the gate minimums: a contract that passes them is liquid by the files' own
        # numbers (before Oct 16: full only at 5 times the minimums, our own number). The volume minimum is the gate's
        # minimum for this time of day (Bader v2.6.1 G04, Oct 19), so an early contract is not scored down
        oi_fit = _clip((contract.get("open_interest") or 0) / self.min_oi)
        vol_fit = _clip((contract.get("volume") or 0) / max(1.0, self.selector.gates.required_volume(trade_type)))
        liq = sub["liq_spread"] * spread_fit + sub["liq_oi"] * oi_fit + sub["liq_volume"] * vol_fit + sub["liq_nbbo"]
        axes["liquidity"] = (liq * self.w["liquidity"], "spread %.1f%%, OI %d, vol %d" % (
            sp * 100, contract.get("open_interest") or 0, contract.get("volume") or 0))

        # 9. Market regime (SPY, QQQ, VIX)
        mkt_vote = dres.axes.get("market", (0, ""))[0]
        # file (original p.9): "SPY and sector are not hostile, or relative strength compensates"; a neutral market
        # (range, or a hostile one compensated by relative strength) is not hostile. The bot has no sector score, so
        # nothing is taken off for it ([scoring] market_not_hostile)
        market = 1.0 if mkt_vote == sign else (sub["market_not_hostile"] if mkt_vote == 0 else 0.0)
        axes["market"] = (market * self.w["market"], regime.label)

        # 10. Event risk and strategy fit
        clear = 0.5 if event_near else 1.0
        # any trade type preferred for the setup timeframe fits, not only the first one
        preferred = self.selector.prefer.get(setup.setup_tf, self.selector.prefer["1h"])
        fit = 1.0 if trade_type in preferred else 0.5
        axes["event"] = ((sub["event_clear"] * clear + sub["event_fit"] * fit) * self.w["event"],
                         "event %s, fit %.1f" % ("near" if event_near else "clear", fit))

        total = sum(v[0] for v in axes.values())
        if self.flow_as_bonus:
            # Bader's expanded version (Oct 14): options flow is not a condition for a technical signal. The flow
            # and unusual-activity axes then only add: the score is the better of the full score and the other
            # axes scaled to 100.
            flow_w = self.w["flow"] + self.w["unusual"]
            technical = (total - axes["flow"][0] - axes["unusual"][0]) * 100.0 / (100.0 - flow_w)
            total = max(total, technical)
        penalties = []
        if flow.conflict or (setup.conflict and self.setup_conflict):
            penalties.append(("conflict", self.pen["conflict"]))
        if event_near and self.pen["event"] > 0:
            penalties.append(("event", self.pen["event"]))
        if contract.get("soft"):
            penalties.append(("spread", self.pen["spread_soft"]))
        total -= sum(p[1] for p in penalties)
        total = round(max(0.0, min(100.0, total)), 1)
        return ScoreResult(total=total, grade=self.grade(total), axes=axes, penalties=penalties)
