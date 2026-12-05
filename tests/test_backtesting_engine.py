import pandas as pd
import pytest

from backtesting import BacktestConfig, BacktestStrategy, run_backtest


class BuyThenClose(BacktestStrategy):
    def next(self):
        if len(self) == 1:
            self.buy()
        elif len(self) == 3 and self.position:
            self.close()


def bars():
    index = pd.date_range("2026-01-05 14:30", periods=4, freq="5min", tz="UTC")
    return pd.DataFrame(
        {
            "open": [10.0, 11.0, 12.0, 13.0],
            "high": [10.5, 11.5, 12.5, 13.5],
            "low": [9.5, 10.5, 11.5, 12.5],
            "close": [10.0, 11.0, 12.0, 13.0],
            "volume": [100.0, 100.0, 100.0, 100.0],
        },
        index=index,
    )


def test_backtest_runs_strategy_and_reports_percentage_per_trade():
    result = run_backtest(
        bars(),
        BuyThenClose,
        BacktestConfig(
            initial_cash=100.0,
            commission_rate=0.0,
            contract_multiplier=1.0,
            stake=1.0,
        ),
        symbol="AAPL",
    )

    assert result.closed_trades == 1
    assert result.profitable_trades == 1
    assert result.win_rate_pct == 100.0
    assert result.ending_value == pytest.approx(102.0)
    assert result.total_return_pct == pytest.approx(2.0)
    assert result.trade_returns[0].symbol == "AAPL"
    assert str(result.trade_returns[0].entry_time.tz) == "UTC"
    assert str(result.trade_returns[0].exit_time.tz) == "UTC"
    assert result.trade_returns[0].net_pnl == pytest.approx(2.0)
    assert result.trade_returns[0].return_pct == pytest.approx(18.18181818)


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda frame: frame.set_axis(frame.index.tz_localize(None)), "timezone-aware"),
        (lambda frame: frame.assign(close=float("nan")), "finite"),
        (lambda frame: frame.assign(high=1.0), "high"),
        (lambda frame: frame.assign(Open=frame["open"]), "unique"),
    ],
)
def test_invalid_bar_data_is_rejected(mutate, message):
    invalid = mutate(bars())
    with pytest.raises(ValueError, match=message):
        run_backtest(
            invalid,
            BuyThenClose,
            BacktestConfig(
                initial_cash=100.0,
                commission_rate=0.0,
                contract_multiplier=1.0,
                stake=1.0,
            ),
        )


def test_strategy_must_use_the_backtest_extension_point():
    class NotBacktestStrategy:
        pass

    with pytest.raises(TypeError, match="BacktestStrategy subclass"):
        run_backtest(
            bars(),
            NotBacktestStrategy,
            BacktestConfig(
                initial_cash=100.0,
                commission_rate=0.0,
                contract_multiplier=1.0,
                stake=1.0,
            ),
        )
