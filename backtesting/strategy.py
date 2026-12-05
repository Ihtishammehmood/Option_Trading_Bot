"""Base class for strategies evaluated by the offline Backtrader runner."""

import backtrader as bt


class BacktestStrategy(bt.Strategy):
    """Strategy extension point with execution history enabled for return analysis.

    Implement entry, exit, and any strategy-specific lifecycle rules in ``next``.
    No trading rules or live-broker integration are provided by this base class.
    """

    def start(self):
        super().start()
        self.set_tradehistory(True)

    def next(self):
        raise NotImplementedError("Backtest strategies must implement next()")
