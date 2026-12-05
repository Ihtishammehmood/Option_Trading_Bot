"""Reusable, offline-only Backtrader execution and percentage-return reporting."""

from dataclasses import dataclass
from typing import Type

import backtrader as bt
import numpy as np
import pandas as pd
import pytz

from backtesting.strategy import BacktestStrategy

OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class BacktestConfig:
    initial_cash: float
    commission_rate: float
    contract_multiplier: float
    stake: float

    def __post_init__(self):
        if not np.isfinite(self.initial_cash) or self.initial_cash <= 0:
            raise ValueError("initial_cash must be a positive finite number")
        if not np.isfinite(self.commission_rate) or self.commission_rate < 0:
            raise ValueError("commission_rate must be a non-negative finite number")
        if not np.isfinite(self.contract_multiplier) or self.contract_multiplier <= 0:
            raise ValueError("contract_multiplier must be a positive finite number")
        if not np.isfinite(self.stake) or self.stake <= 0:
            raise ValueError("stake must be a positive finite number")


@dataclass(frozen=True)
class TradeReturn:
    trade_ref: int
    symbol: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    net_pnl: float
    return_pct: float


@dataclass(frozen=True)
class BacktestResult:
    starting_cash: float
    ending_value: float
    total_return_pct: float
    closed_trades: int
    profitable_trades: int
    win_rate_pct: float
    trade_returns: tuple[TradeReturn, ...]


class _PercentageTradeReturns(bt.Analyzer):
    """Measure each closed trade's net P&L against its total entry notional."""

    params = (("contract_multiplier", 1.0),)

    def start(self):
        self.returns = []

    def notify_trade(self, trade):
        if not trade.isclosed:
            return

        entry_notional = 0.0
        previous_size = 0
        for update in trade.history:
            current_size = update.status.size
            opened_size = max(abs(current_size) - abs(previous_size), 0)
            entry_notional += opened_size * abs(update.event.price) * self.p.contract_multiplier
            previous_size = current_size

        if entry_notional <= 0:
            raise RuntimeError("Cannot calculate trade return without positive entry notional")

        entry_time = pd.Timestamp(bt.num2date(trade.dtopen, tz=trade.data._tz, naive=False))
        exit_time = pd.Timestamp(bt.num2date(trade.dtclose, tz=trade.data._tz, naive=False))
        self.returns.append(
            TradeReturn(
                trade_ref=trade.ref,
                symbol=trade.data._name,
                entry_time=entry_time,
                exit_time=exit_time,
                net_pnl=float(trade.pnlcomm),
                return_pct=float(trade.pnlcomm / entry_notional * 100.0),
            )
        )


def _validated_ohlcv(data: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(data, pd.DataFrame):
        raise TypeError("data must be a pandas DataFrame")
    if data.empty:
        raise ValueError("data must contain at least one completed bar")
    if not isinstance(data.index, pd.DatetimeIndex):
        raise TypeError("data must use a DatetimeIndex")
    if data.index.tz is None:
        raise ValueError("bar timestamps must be timezone-aware")
    if not data.index.is_monotonic_increasing or data.index.has_duplicates:
        raise ValueError("bar timestamps must be strictly increasing and unique")

    frame = data.copy()
    frame.index = frame.index.tz_convert("UTC")
    frame.columns = [str(column).lower() for column in frame.columns]
    if not frame.columns.is_unique:
        raise ValueError("OHLCV column names must be unique, ignoring case")
    missing = [column for column in OHLCV_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError("missing OHLCV columns: %s" % ", ".join(missing))

    frame = frame.loc[:, list(OHLCV_COLUMNS)].astype(float)
    values = frame.to_numpy()
    if not np.isfinite(values).all():
        raise ValueError("OHLCV values must be finite")
    if (frame[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError("OHLC prices must be positive")
    if (frame["volume"] < 0).any():
        raise ValueError("volume must be non-negative")
    if (frame["high"] < frame[["open", "close"]].max(axis=1)).any():
        raise ValueError("each high must be greater than or equal to its open and close")
    if (frame["low"] > frame[["open", "close"]].min(axis=1)).any():
        raise ValueError("each low must be less than or equal to its open and close")
    if (frame["high"] < frame["low"]).any():
        raise ValueError("each high must be greater than or equal to its low")
    return frame


def run_backtest(
    data: pd.DataFrame,
    strategy: Type[BacktestStrategy],
    config: BacktestConfig,
    symbol: str = "DATA",
) -> BacktestResult:
    """Run one strategy against validated, closed OHLCV bars.

    Strategies are stepped bar-by-bar. Data must contain completed bars only;
    this function cannot determine whether an upstream data provider included
    a still-forming bar.
    """
    if not isinstance(strategy, type) or not issubclass(strategy, BacktestStrategy):
        raise TypeError("strategy must be a BacktestStrategy subclass")
    if not symbol.strip():
        raise ValueError("symbol must not be empty")

    frame = _validated_ohlcv(data)
    cerebro = bt.Cerebro(stdstats=False, runonce=False)
    feed = bt.feeds.PandasData(
        dataname=frame,
        datetime=None,
        tz=pytz.UTC,
        open="open",
        high="high",
        low="low",
        close="close",
        volume="volume",
        openinterest=-1,
    )
    feed._name = symbol.strip().upper()
    cerebro.adddata(feed)
    cerebro.addstrategy(strategy)
    cerebro.addsizer(bt.sizers.FixedSize, stake=config.stake)
    cerebro.broker.setcash(config.initial_cash)
    cerebro.broker.setcommission(
        commission=config.commission_rate,
        mult=config.contract_multiplier,
        commtype=bt.CommInfoBase.COMM_PERC,
        stocklike=True,
        percabs=True,
    )
    cerebro.addanalyzer(
        _PercentageTradeReturns,
        _name="percentage_trade_returns",
        contract_multiplier=config.contract_multiplier,
    )

    strategies = cerebro.run()
    ending_value = float(cerebro.broker.getvalue())
    trades = tuple(strategies[0].analyzers.percentage_trade_returns.returns)
    profitable_trades = sum(trade.return_pct > 0 for trade in trades)
    win_rate_pct = (profitable_trades / len(trades) * 100.0) if trades else 0.0

    return BacktestResult(
        starting_cash=config.initial_cash,
        ending_value=ending_value,
        total_return_pct=(ending_value / config.initial_cash - 1.0) * 100.0,
        closed_trades=len(trades),
        profitable_trades=profitable_trades,
        win_rate_pct=win_rate_pct,
        trade_returns=trades,
    )
