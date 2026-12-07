import pandas as pd
import pytest

from backtesting import (
    BacktestConfig,
    BacktestStrategy,
    DailyUpsideLaunchOptionProxy,
    run_backtest,
)
from backtesting.plotting import save_backtest_plot


class BuyThenClose(BacktestStrategy):
    def next(self):
        if len(self) == 1:
            self.buy()
        elif len(self) == 3 and self.position:
            self.close()


class RiskSizedBuy(BacktestStrategy):
    observed_size = None

    def risk_per_unit(self, price):
        return price * 0.10

    def next(self):
        if len(self) == 1:
            self.buy()
        elif len(self) == 2:
            type(self).observed_size = self.position.size


class LoseThenRetry(BacktestStrategy):
    def next(self):
        if self.risk_limits_breached():
            return
        if len(self) == 1:
            self.buy()
        elif len(self) == 2 and self.position:
            self.close()
        elif len(self) >= 3 and not self.position:
            self.buy()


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
    assert len(result.equity_curve) == len(bars())
    assert result.equity_curve[0].value == pytest.approx(100.0)
    assert result.equity_curve[-1].value == pytest.approx(102.0)


def test_backtest_plot_saves_equity_drawdown_and_price_chart(tmp_path):
    option_bars = bars()
    result = run_backtest(
        option_bars,
        BuyThenClose,
        BacktestConfig(
            initial_cash=100.0,
            commission_rate=0.0,
            contract_multiplier=1.0,
            stake=1.0,
        ),
        symbol="AAPL",
    )

    output = save_backtest_plot(
        result,
        option_bars,
        tmp_path / "backtest.png",
        title="AAPL test",
    )

    assert output.is_file()
    assert output.stat().st_size > 0
    assert output.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_option_multiplier_is_applied_to_cash_and_trade_pnl():
    result = run_backtest(
        bars(),
        BuyThenClose,
        BacktestConfig(
            initial_cash=10_000.0,
            commission_rate=0.0,
            contract_multiplier=100.0,
            stake=1.0,
            max_position_pct=10.0,
        ),
        symbol="AAPL_OPTION",
    )

    assert result.ending_value == pytest.approx(10_200.0)
    assert result.trade_returns[0].net_pnl == pytest.approx(200.0)
    assert result.trade_returns[0].return_pct == pytest.approx(18.18181818)


def test_position_size_is_limited_by_per_trade_stop_risk():
    RiskSizedBuy.observed_size = None
    run_backtest(
        bars(),
        RiskSizedBuy,
        BacktestConfig(
            initial_cash=1_000.0,
            commission_rate=0.0,
            contract_multiplier=1.0,
            stake=100.0,
            risk_per_trade_pct=1.0,
            max_position_pct=100.0,
        ),
        symbol="AAPL",
    )

    assert RiskSizedBuy.observed_size == 10


def test_daily_loss_limit_halts_new_entries():
    frame = bars().copy()
    frame.loc[:, "open"] = [10.0, 10.0, 6.0, 6.0]
    frame.loc[:, "high"] = [10.5, 10.5, 6.5, 6.5]
    frame.loc[:, "low"] = [9.5, 9.5, 5.5, 5.5]
    frame.loc[:, "close"] = [10.0, 10.0, 6.0, 6.0]

    result = run_backtest(
        frame,
        LoseThenRetry,
        BacktestConfig(
            initial_cash=1_000.0,
            commission_rate=0.0,
            contract_multiplier=1.0,
            stake=100.0,
            max_daily_loss_pct=3.0,
        ),
        symbol="AAPL",
    )

    assert result.closed_trades == 1
    assert result.maximum_daily_loss_pct == pytest.approx(4.0)
    assert result.risk_halted
    assert result.risk_halt_reason == "daily loss limit reached"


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


@pytest.mark.parametrize(
    "risk_settings",
    [
        {"risk_per_trade_pct": 0.0},
        {"risk_per_trade_pct": 101.0},
        {"max_position_pct": 0.0},
        {"max_daily_loss_pct": 101.0},
        {"max_drawdown_pct": -1.0},
    ],
)
def test_invalid_risk_limits_are_rejected(risk_settings):
    with pytest.raises(ValueError, match="must be in"):
        BacktestConfig(
            initial_cash=100.0,
            commission_rate=0.0,
            contract_multiplier=1.0,
            stake=1.0,
            **risk_settings,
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


def test_daily_bot_filter_proxy_uses_underlying_feed_to_trade_option_bars():
    index = pd.date_range(
        "2026-01-02", periods=60, freq="B", tz="America/New_York"
    )
    underlying = pd.DataFrame(
        {
            "open": [99.0] * 60,
            "high": [101.0] * 60,
            "low": [99.0] * 60,
            "close": [100.0] * 60,
            "volume": [100.0] * 60,
        },
        index=index,
    )
    underlying.iloc[55] = [101.0, 106.0, 100.0, 105.5, 200.0]
    underlying.iloc[56] = [104.0, 105.0, 103.0, 104.0, 100.0]
    underlying.iloc[57] = [103.0, 104.0, 101.0, 102.0, 100.0]
    option = pd.DataFrame(
        {
            "open": [2.0] * 60,
            "high": [2.2] * 60,
            "low": [1.8] * 60,
            "close": [2.0] * 60,
            "volume": [100.0] * 60,
        },
        index=index,
    )

    result = run_backtest(
        option,
        DailyUpsideLaunchOptionProxy,
        BacktestConfig(
            initial_cash=25_000,
            commission_rate=0,
            contract_multiplier=1,
            stake=100,
        ),
        symbol="AAPL_OPTION",
        additional_feeds={"AAPL_UNDERLYING": underlying},
        strategy_params={
            "underlying_feed_name": "AAPL_UNDERLYING",
            "atr_period": 14,
            "volume_period": 50,
            "range_atr_mult": 1.5,
            "close_pos_min": 0.75,
            "volume_mult": 1.5,
            "premium_stop_pct": 0.4,
        },
    )

    assert result.closed_trades == 1
    assert result.trade_returns[0].entry_time.date() > index[55].date()


def test_daily_proxy_takes_profit_at_configured_premium_r_multiple():
    index = pd.date_range(
        "2026-01-02", periods=60, freq="B", tz="America/New_York"
    )
    underlying = pd.DataFrame(
        {
            "open": [99.0] * 60,
            "high": [101.0] * 60,
            "low": [99.0] * 60,
            "close": [100.0] * 60,
            "volume": [100.0] * 60,
        },
        index=index,
    )
    underlying.iloc[55] = [101.0, 106.0, 100.0, 105.5, 200.0]
    underlying.iloc[56] = [104.0, 105.0, 104.0, 104.5, 100.0]
    underlying.iloc[57] = [104.0, 106.0, 104.0, 105.0, 100.0]
    option = pd.DataFrame(
        {
            "open": [2.0] * 60,
            "high": [2.2] * 60,
            "low": [1.8] * 60,
            "close": [2.0] * 60,
            "volume": [100.0] * 60,
        },
        index=index,
    )
    option.iloc[57, option.columns.get_loc("high")] = 3.8

    result = run_backtest(
        option,
        DailyUpsideLaunchOptionProxy,
        BacktestConfig(
            initial_cash=25_000,
            commission_rate=0,
            contract_multiplier=1,
            stake=100,
        ),
        symbol="AAPL_OPTION",
        additional_feeds={"AAPL_UNDERLYING": underlying},
        strategy_params={
            "underlying_feed_name": "AAPL_UNDERLYING",
            "atr_period": 14,
            "volume_period": 50,
            "range_atr_mult": 1.5,
            "close_pos_min": 0.75,
            "volume_mult": 1.5,
            "premium_stop_pct": 0.4,
            "premium_target_r": 2.0,
        },
    )

    assert result.closed_trades == 1
    assert result.trade_returns[0].return_pct == pytest.approx(80.0)


def test_daily_proxy_premium_stop_is_filled_from_option_low():
    index = pd.date_range(
        "2026-01-02", periods=60, freq="B", tz="America/New_York"
    )
    underlying = pd.DataFrame(
        {
            "open": [99.0] * 60,
            "high": [101.0] * 60,
            "low": [99.0] * 60,
            "close": [100.0] * 60,
            "volume": [100.0] * 60,
        },
        index=index,
    )
    underlying.iloc[55] = [101.0, 106.0, 100.0, 105.5, 200.0]
    underlying.iloc[56] = [104.0, 105.0, 104.0, 104.5, 100.0]
    underlying.iloc[57] = [104.0, 105.0, 104.0, 104.5, 100.0]
    option = pd.DataFrame(
        {
            "open": [2.0] * 60,
            "high": [2.2] * 60,
            "low": [1.8] * 60,
            "close": [2.0] * 60,
            "volume": [100.0] * 60,
        },
        index=index,
    )
    option.iloc[57, option.columns.get_loc("low")] = 1.0

    result = run_backtest(
        option,
        DailyUpsideLaunchOptionProxy,
        BacktestConfig(
            initial_cash=25_000,
            commission_rate=0,
            contract_multiplier=1,
            stake=100,
        ),
        symbol="AAPL_OPTION",
        additional_feeds={"AAPL_UNDERLYING": underlying},
        strategy_params={
            "underlying_feed_name": "AAPL_UNDERLYING",
            "atr_period": 14,
            "volume_period": 50,
            "range_atr_mult": 1.5,
            "close_pos_min": 0.75,
            "volume_mult": 1.5,
            "premium_stop_pct": 0.4,
            "premium_target_r": 2.0,
        },
    )

    assert result.closed_trades == 1
    assert result.trade_returns[0].return_pct == pytest.approx(-40.0)
