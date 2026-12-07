"""Daily-only adaptation of the bot's configured daily upside-launch filter."""

import math

import backtrader as bt

from backtesting.strategy import BacktestStrategy


class DailyUpsideLaunchOptionProxy(BacktestStrategy):
    """Trade one fixed call contract when the bot's daily filter 06 fires.

    This intentionally reproduces only filter 06's daily trigger. It does not
    implement the live direction gate, candidate scoring, chain selection,
    Greeks, flow, or intraday risk management.
    """

    params = (
        ("underlying_feed_name", "AAPL_UNDERLYING"),
        ("atr_period", 14),
        ("volume_period", 50),
        ("range_atr_mult", 1.5),
        ("close_pos_min", 0.75),
        ("volume_mult", 1.5),
        ("premium_stop_pct", 0.40),
        ("premium_target_r", 2.0),
    )

    def __init__(self):
        if self.p.atr_period < 1 or self.p.volume_period < 2:
            raise ValueError("ATR period must be positive and volume period at least two")
        if self.p.range_atr_mult <= 0 or self.p.volume_mult <= 0:
            raise ValueError("range and volume multipliers must be positive")
        if not 0 < self.p.close_pos_min <= 1:
            raise ValueError("close_pos_min must be in (0, 1]")
        if not 0 < self.p.premium_stop_pct < 1:
            raise ValueError("premium_stop_pct must be in (0, 1)")
        if self.p.premium_target_r <= 0:
            raise ValueError("premium_target_r must be positive")

        self.option = self.data
        self.underlying = self.getdatabyname(self.p.underlying_feed_name)
        if self.underlying is None:
            raise ValueError(
                "missing underlying feed %r" % self.p.underlying_feed_name
            )
        self.atr = bt.indicators.ATR(self.underlying, period=self.p.atr_period)
        self.volume_average = bt.indicators.SMA(
            self.underlying.volume, period=self.p.volume_period
        )
        self.pending_order = None
        self.pending_entry = False
        self.entry_order_bar = None
        self.stop_order = None
        self.target_order = None
        self.entry_price = None
        self.underlying_stop = None
        self.risk_rejections = 0

    def notify_order(self, order):
        if order.status in (order.Submitted, order.Accepted, order.Partial):
            return
        if (
            self.pending_order is not None
            and order.ref == self.pending_order.ref
        ):
            self.pending_order = None
            self.pending_entry = False
        if self.stop_order is not None and order.ref == self.stop_order.ref:
            self.stop_order = None
        if self.target_order is not None and order.ref == self.target_order.ref:
            self.target_order = None
        if order.status == order.Completed:
            if order.isbuy():
                self.entry_price = float(order.executed.price)
                premium_risk = self.risk_per_unit(self.entry_price)
                stop_price = self.entry_price - premium_risk
                self.stop_order = self.sell(
                    data=self.option,
                    size=abs(self.position.size),
                    exectype=bt.Order.Stop,
                    price=stop_price,
                )
                self.target_order = self.sell(
                    data=self.option,
                    size=abs(self.position.size),
                    exectype=bt.Order.Limit,
                    price=(
                        self.entry_price
                        + self.p.premium_target_r * premium_risk
                    ),
                    oco=self.stop_order,
                )
            elif order.issell():
                self.entry_price = None
                self.underlying_stop = None

    def risk_per_unit(self, price):
        return price * self.p.premium_stop_pct

    def _close_position(self):
        for protective_order in (self.stop_order, self.target_order):
            if protective_order is not None and protective_order.alive():
                self.cancel(protective_order)
        self.stop_order = None
        self.target_order = None
        self.pending_entry = False
        self.pending_order = self.close(data=self.option)

    def next(self):
        if not len(self.option) or not len(self.underlying):
            return
        if self.option.datetime.date(0) != self.underlying.datetime.date(0):
            return

        if self.risk_limits_breached():
            if self.pending_order is not None:
                if self.pending_entry and self.pending_order.alive():
                    self.cancel(self.pending_order)
            elif self.position:
                self._close_position()
            return

        if self.pending_order is not None:
            if (
                self.pending_entry
                and self.entry_order_bar is not None
                and len(self.option) > self.entry_order_bar
                and self.pending_order.alive()
            ):
                self.cancel(self.pending_order)
            return

        if self.position:
            final_bar = len(self.option) >= self.option.buflen() - 1
            if (
                float(self.underlying.low[0]) <= self.underlying_stop
                or final_bar
            ):
                self._close_position()
            return

        if len(self.underlying) <= self.p.volume_period:
            return
        bar_range = float(self.underlying.high[0] - self.underlying.low[0])
        atr_value = float(self.atr[0])
        previous_volume_average = float(self.volume_average[-1])
        if (
            not math.isfinite(atr_value)
            or atr_value <= 0
            or not math.isfinite(previous_volume_average)
            or previous_volume_average <= 0
            or bar_range <= 0
        ):
            return

        close_position = (
            float(self.underlying.close[0] - self.underlying.low[0]) / bar_range
        )
        volume_ratio = float(self.underlying.volume[0]) / previous_volume_average
        launch = (
            bar_range >= self.p.range_atr_mult * atr_value
            and close_position >= self.p.close_pos_min
            and float(self.underlying.close[0]) > float(self.underlying.high[-1])
            and float(self.underlying.close[0]) > float(self.underlying.open[0])
            and volume_ratio >= self.p.volume_mult
        )
        if launch and len(self.option) < self.option.buflen():
            self.underlying_stop = float(
                self.underlying.low[0] + 0.5 * bar_range
            )
            order = self.buy(
                data=self.option,
                exectype=bt.Order.Limit,
                price=float(self.option.close[0]),
            )
            if order is not None:
                self.pending_order = order
                self.pending_entry = True
                self.entry_order_bar = len(self.option)
