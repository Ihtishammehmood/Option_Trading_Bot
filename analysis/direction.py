"""Direction gate for production candidate detection.

The v2.7 bias router handles timeframe conflicts after candidate generation. Direction
confirmation here uses closed-bar 15m momentum, volume, market regime and the setup itself.
"""

from dataclasses import dataclass, field

from analysis.indicators import last

@dataclass
class DirectionResult:
    direction: str
    axes: dict
    bull: int
    bear: int
    reversal: bool
    reason: str
    setup: object = None
    extra: dict = field(default_factory=dict)


class DirectionGate:
    def __init__(self, cfg):
        self.min_agree = cfg.int("direction", "min_agree")
        self.max_oppose = cfg.int("direction", "max_oppose")
        self.rvol_threshold = cfg.float("direction", "rvol_threshold")
        self.confirm_axes = [name for name in cfg.list("direction", "confirm_axes") if name != "vwap"]
        unknown = [name for name in self.confirm_axes if name not in ("momentum", "volume", "market")]
        if unknown:
            raise ValueError("[direction] confirm_axes has unknown axes: %s" % ", ".join(unknown))
        self.min_confirm = cfg.int("direction", "min_confirmations")
        self.flow_confirms = cfg.bool("direction", "flow_confirms")

    def axes(self, ctx, setups, regime, rs_note=None):
        axes = {}
        daily_bias = ctx.biases.get("1D")
        daily_state = getattr(daily_bias, "state", None)
        if isinstance(daily_bias, dict):
            daily_state = daily_bias.get("state")
        daily_vote = 1 if daily_state == "BULLISH" else (-1 if daily_state == "BEARISH" else 0)
        axes["trend"] = (daily_vote, "1D bias %s" % (daily_state or "DATA_UNAVAILABLE"))
        call, put = setups.get("CALL"), setups.get("PUT")
        if call and not put:
            axes["level"] = (1, call.primary.name)
        elif put and not call:
            axes["level"] = (-1, put.primary.name)
        else:
            axes["level"] = (0, "no clear level event")
        h = ctx.m15i
        rsi_now = last(h.rsi)
        rsi_prev = float(h.rsi.values[-2]) if len(h.rsi) > 2 else None
        hist_now = last(h.macd_hist)
        hist_prev = float(h.macd_hist.values[-2]) if len(h.macd_hist) > 2 else None
        if rsi_now is not None and rsi_prev is not None and hist_now is not None and hist_prev is not None:
            if rsi_now > 50 and (rsi_now >= rsi_prev or hist_now >= hist_prev):
                axes["momentum"] = (1, "15m RSI %.0f" % rsi_now)
            elif rsi_now < 50 and (rsi_now <= rsi_prev or hist_now <= hist_prev):
                axes["momentum"] = (-1, "15m RSI %.0f" % rsi_now)
            else:
                axes["momentum"] = (0, "15m RSI %.0f" % rsi_now)
        else:
            axes["momentum"] = (0, "not enough 15m data")
        prev_close = float(ctx.daily["close"].iloc[-1]) if len(ctx.daily) else None
        closed_price = float(ctx.m5["close"].iloc[-1]) if len(ctx.m5) else None
        day_change = (closed_price / prev_close - 1.0) if (closed_price and prev_close) else 0.0
        if ctx.rvol is not None and ctx.rvol >= self.rvol_threshold:
            axes["volume"] = (1 if day_change > 0 else -1, "relative volume %.1fx" % ctx.rvol)
        else:
            axes["volume"] = (0, "relative volume %s" % ("%.1fx" % ctx.rvol if ctx.rvol is not None else "n/a"))
        bias = regime.bias
        axes["market"] = (bias, "%s regime" % regime.label)
        if rs_note:
            axes["market"] = (axes["market"][0], axes["market"][1] + ", " + rs_note)
        return axes

    def decide(self, ctx, setups, regime, rs_direction=None):
        rs_note = None
        if rs_direction:
            rs_note = "relative strength %s" % ("up" if rs_direction == "CALL" else "down")
        axes = self.axes(ctx, setups, regime, rs_note)
        if rs_direction == "CALL" and axes["market"][0] < 0:
            axes["market"] = (0, axes["market"][1] + " (compensated)")
        if rs_direction == "PUT" and axes["market"][0] > 0:
            axes["market"] = (0, axes["market"][1] + " (compensated)")
        decision_axes = {name: vote for name, vote in axes.items() if name != "trend"}
        bull = sum(1 for v, _n in decision_axes.values() if v > 0)
        bear = sum(1 for v, _n in decision_axes.values() if v < 0)
        for direction, agree, oppose in (("CALL", bull, bear), ("PUT", bear, bull)):
            setup = setups.get(direction)
            if setup is None:
                continue
            sign = 1 if direction == "CALL" else -1
            if setup.reversal:
                if agree >= self.min_agree - 1 and oppose <= self.max_oppose + 1:
                    return DirectionResult(direction, axes, bull, bear, axes["trend"][0] != sign,
                                           "reversal, %d of %d active axes agree" % (agree, len(decision_axes)), setup)
                continue
            confirms = [name for name in self.confirm_axes if axes[name][0] == sign]
            if len(confirms) >= self.min_confirm:
                return DirectionResult(direction, axes, bull, bear, False,
                                       "setup confirmed by %s" % ", ".join(confirms), setup)
            if self.flow_confirms:
                result = DirectionResult(direction, axes, bull, bear, False,
                                         "setup without a technical confirmation: options flow must confirm", setup)
                result.extra["flow_needed"] = True
                return result
        best = setups.get("CALL") or setups.get("PUT")
        return DirectionResult("NEUTRAL", axes, bull, bear, False,
                               "no independent confirmation (axes %d up / %d down)" % (bull, bear), best)
