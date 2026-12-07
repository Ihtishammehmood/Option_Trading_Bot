"""Reusable, offline-only Backtrader execution and percentage-return reporting."""

from dataclasses import dataclass
import math
from typing import Mapping, Optional, Type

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
    risk_per_trade_pct: float = 1.0
    max_position_pct: float = 10.0
    max_daily_loss_pct: float = 3.0
    max_drawdown_pct: float = 15.0

    def __post_init__(self):
        if not np.isfinite(self.initial_cash) or self.initial_cash <= 0:
            raise ValueError("initial_cash must be a positive finite number")
        if not np.isfinite(self.commission_rate) or self.commission_rate < 0:
            raise ValueError("commission_rate must be a non-negative finite number")
        if not np.isfinite(self.contract_multiplier) or self.contract_multiplier <= 0:
            raise ValueError("contract_multiplier must be a positive finite number")
        if not np.isfinite(self.stake) or self.stake <= 0:
            raise ValueError("stake must be a positive finite number")
        for name in (
            "risk_per_trade_pct",
            "max_position_pct",
            "max_daily_loss_pct",
            "max_drawdown_pct",
        ):
            value = getattr(self, name)
            if not np.isfinite(value) or not 0 < value <= 100:
                raise ValueError("%s must be in (0, 100]" % name)


@dataclass(frozen=True)
class TradeReturn:
    trade_ref: int
    symbol: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    net_pnl: float
    return_pct: float


@dataclass(frozen=True)
class EquityPoint:
    timestamp: pd.Timestamp
    value: float


@dataclass(frozen=True)
class BacktestResult:
    starting_cash: float
    ending_value: float
    total_return_pct: float
    closed_trades: int
    profitable_trades: int
    win_rate_pct: float
    trade_returns: tuple[TradeReturn, ...]
    equity_curve: tuple[EquityPoint, ...] = ()
    maximum_drawdown_pct: float = 0.0
    maximum_daily_loss_pct: float = 0.0
    risk_rejections: int = 0
    risk_halted: bool = False
    risk_halt_reason: Optional[str] = None


class _OptionCommissionInfo(bt.CommInfoBase):
    """Model long option contracts as premium x contract multiplier."""

    params = (
        ("commission", 0.0),
        ("mult", 100.0),
        ("stocklike", True),
        ("commtype", bt.CommInfoBase.COMM_PERC),
        ("percabs", True),
    )

    def getsize(self, price, cash):
        contract_cost = price * self.p.mult
        return int(cash // contract_cost) if contract_cost > 0 else 0

    def getoperationcost(self, size, price):
        return abs(size) * price * self.p.mult

    def getvaluesize(self, size, price):
        return size * price * self.p.mult

    def getvalue(self, position, price):
        return position.size * price * self.p.mult

    def profitandloss(self, size, price, newprice):
        return size * (newprice - price) * self.p.mult

    def _getcommission(self, size, price, pseudoexec):
        return abs(size) * price * self.p.mult * self.p.commission


class _RiskManagedSizer(bt.Sizer):
    """Size entries by stop risk, account exposure, available cash, and max units."""

    params = (
        ("max_units", 1),
        ("risk_per_trade_pct", 1.0),
        ("max_position_pct", 10.0),
        ("contract_multiplier", 100.0),
    )

    def _getsizing(self, comminfo, cash, data, isbuy):
        position = self.strategy.getposition(data)
        if not isbuy:
            return abs(position.size)
        if getattr(self.strategy, "risk_halted", False):
            return 0

        price = float(data.close[0])
        multiplier = self.p.contract_multiplier
        if not math.isfinite(price) or price <= 0:
            return 0

        risk_per_unit = getattr(self.strategy, "risk_per_unit", None)
        if callable(risk_per_unit):
            stop_risk = float(risk_per_unit(price))
            if not math.isfinite(stop_risk) or stop_risk <= 0:
                return 0
            stop_price = max(price - stop_risk, 0.01)
            risk_budget = self.broker.getvalue() * self.p.risk_per_trade_pct / 100.0
            risk_per_contract = (
                stop_risk * multiplier
                + comminfo.getcommission(1, price)
                + comminfo.getcommission(1, stop_price)
            )
            risk_units = (
                math.floor(risk_budget / risk_per_contract)
                if risk_per_contract > 0
                else 0
            )
        else:
            risk_units = int(self.p.max_units)

        allocation = self.broker.getvalue() * self.p.max_position_pct / 100.0
        unit_cost = price * multiplier
        entry_commission = comminfo.getcommission(1, price)
        allocation_units = math.floor(allocation / unit_cost)
        cash_units = math.floor(cash / (unit_cost + entry_commission))
        units = min(
            int(self.p.max_units),
            risk_units,
            allocation_units,
            cash_units,
        )
        if units <= 0 and callable(risk_per_unit):
            if hasattr(self.strategy, "risk_rejections"):
                self.strategy.risk_rejections += 1
        return max(0, units)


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


class _EquityCurve(bt.Analyzer):
    """Capture portfolio value at each primary-data bar for plotting."""

    def start(self):
        self.points = []

    def next(self):
        timestamp = pd.Timestamp(
            bt.num2date(
                self.strategy.data.datetime[0],
                tz=self.strategy.data._tz,
                naive=False,
            )
        )
        self.points.append(
            EquityPoint(
                timestamp=timestamp,
                value=float(self.strategy.broker.getvalue()),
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
    *,
    additional_feeds: Optional[Mapping[str, pd.DataFrame]] = None,
    strategy_params: Optional[Mapping[str, object]] = None,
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
    if additional_feeds is not None and not isinstance(additional_feeds, Mapping):
        raise TypeError("additional_feeds must map feed names to pandas DataFrames")
    if strategy_params is not None and not isinstance(strategy_params, Mapping):
        raise TypeError("strategy_params must be a mapping")

    frame = _validated_ohlcv(data)
    cerebro = bt.Cerebro(stdstats=False, runonce=False)
    feeds = [(symbol.strip().upper(), frame)]
    feed_names = {feeds[0][0]}
    for name, feed_data in (additional_feeds or {}).items():
        normalized_name = str(name).strip().upper()
        if not normalized_name:
            raise ValueError("additional feed names must not be empty")
        if normalized_name in feed_names:
            raise ValueError("feed names must be unique: %s" % normalized_name)
        feed_names.add(normalized_name)
        feeds.append((normalized_name, _validated_ohlcv(feed_data)))
    for name, feed_frame in feeds:
        feed = bt.feeds.PandasData(
            dataname=feed_frame,
            datetime=None,
            tz=pytz.UTC,
            open="open",
            high="high",
            low="low",
            close="close",
            volume="volume",
            openinterest=-1,
        )
        feed._name = name
        cerebro.adddata(feed)
    params = dict(strategy_params or {})
    params.setdefault("max_daily_loss_pct", config.max_daily_loss_pct)
    params.setdefault("max_drawdown_pct", config.max_drawdown_pct)
    cerebro.addstrategy(strategy, **params)
    cerebro.addsizer(
        _RiskManagedSizer,
        max_units=int(config.stake),
        risk_per_trade_pct=config.risk_per_trade_pct,
        max_position_pct=config.max_position_pct,
        contract_multiplier=config.contract_multiplier,
    )
    cerebro.broker.setcash(config.initial_cash)
    cerebro.broker.addcommissioninfo(
        _OptionCommissionInfo(
            commission=config.commission_rate,
            mult=config.contract_multiplier,
        )
    )
    cerebro.addanalyzer(
        _PercentageTradeReturns,
        _name="percentage_trade_returns",
        contract_multiplier=config.contract_multiplier,
    )
    cerebro.addanalyzer(_EquityCurve, _name="equity_curve")
    cerebro.addanalyzer(bt.analyzers.DrawDown, _name="drawdown")

    strategies = cerebro.run()
    ending_value = float(cerebro.broker.getvalue())
    trades = tuple(strategies[0].analyzers.percentage_trade_returns.returns)
    equity_curve = tuple(strategies[0].analyzers.equity_curve.points)
    drawdown = strategies[0].analyzers.drawdown.get_analysis().max.drawdown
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
        equity_curve=equity_curve,
        maximum_drawdown_pct=float(drawdown),
        maximum_daily_loss_pct=float(
            getattr(strategies[0], "maximum_daily_loss_pct", 0.0)
        ),
        risk_rejections=int(getattr(strategies[0], "risk_rejections", 0)),
        risk_halted=bool(getattr(strategies[0], "risk_halted", False)),
        risk_halt_reason=getattr(strategies[0], "risk_halt_reason", None),
    )
