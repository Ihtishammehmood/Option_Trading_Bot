"""Base class for strategies evaluated by the offline Backtrader runner."""

import backtrader as bt


class BacktestStrategy(bt.Strategy):
    """Strategy extension point with execution history enabled for return analysis.

    Implement entry, exit, and any strategy-specific lifecycle rules in ``next``.
    No trading rules or live-broker integration are provided by this base class.
    """

    params = (
        ("max_daily_loss_pct", 3.0),
        ("max_drawdown_pct", 15.0),
    )

    def start(self):
        super().start()
        self.set_tradehistory(True)
        equity = float(self.broker.getvalue())
        self._risk_peak_equity = equity
        self._risk_last_equity = equity
        self._risk_session_date = None
        self._risk_session_start_equity = equity
        self.maximum_daily_loss_pct = 0.0
        self.risk_halted = False
        self.risk_halt_reason = None

    def risk_limits_breached(self):
        """Track account loss limits; callers should stop entries when this returns true."""
        if self.risk_halted:
            return True

        equity = float(self.broker.getvalue())
        session_date = self.data.datetime.date(0)
        if session_date != self._risk_session_date:
            self._risk_session_date = session_date
            self._risk_session_start_equity = self._risk_last_equity

        self._risk_peak_equity = max(self._risk_peak_equity, equity)
        daily_loss_pct = max(
            0.0,
            (
                (self._risk_session_start_equity - equity)
                / self._risk_session_start_equity
                * 100.0
                if self._risk_session_start_equity > 0
                else 0.0
            ),
        )
        self._risk_last_equity = equity
        self.maximum_daily_loss_pct = max(
            self.maximum_daily_loss_pct, daily_loss_pct
        )
        drawdown_pct = (
            (self._risk_peak_equity - equity) / self._risk_peak_equity * 100.0
            if self._risk_peak_equity > 0
            else 0.0
        )

        if daily_loss_pct >= self.p.max_daily_loss_pct:
            self.risk_halted = True
            self.risk_halt_reason = "daily loss limit reached"
        elif drawdown_pct >= self.p.max_drawdown_pct:
            self.risk_halted = True
            self.risk_halt_reason = "maximum drawdown limit reached"
        return self.risk_halted

    def next(self):
        raise NotImplementedError("Backtest strategies must implement next()")
