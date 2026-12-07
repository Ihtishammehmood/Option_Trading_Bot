"""Plot Backtrader equity, drawdown, and option-price context."""

from pathlib import Path

import pandas as pd

from backtesting.engine import BacktestResult


def save_backtest_plot(
    result: BacktestResult,
    option_bars: pd.DataFrame,
    output_path: Path,
    *,
    title: str = "Backtest results",
) -> Path:
    """Save an equity/drawdown/option-price chart and return its path."""
    if not result.equity_curve:
        raise ValueError("backtest result has no equity curve to plot")
    if option_bars.empty or "close" not in option_bars.columns:
        raise ValueError("option_bars must contain at least one close price")

    import matplotlib

    matplotlib.use("Agg", force=True)
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    equity = pd.Series(
        [point.value for point in result.equity_curve],
        index=pd.DatetimeIndex([point.timestamp for point in result.equity_curve]),
        dtype=float,
    )
    peaks = equity.cummax()
    drawdown_pct = (equity / peaks - 1.0) * 100.0
    option_index = pd.DatetimeIndex(option_bars.index).tz_convert("UTC")
    option_close = pd.Series(
        option_bars["close"].to_numpy(dtype=float),
        index=option_index,
        dtype=float,
    )

    figure, axes = plt.subplots(
        3,
        1,
        figsize=(12, 10),
        sharex=True,
        gridspec_kw={"height_ratios": [2, 1, 1.5]},
    )
    equity_axis, drawdown_axis, option_axis = axes

    equity_axis.plot(equity.index, equity.values, color="#1769aa", linewidth=1.8)
    equity_axis.axhline(
        result.starting_cash,
        color="#777777",
        linestyle="--",
        linewidth=1,
        label="Starting cash",
    )
    equity_axis.set_ylabel("Account value ($)")
    equity_axis.set_title(title)
    equity_axis.grid(True, alpha=0.25)
    equity_axis.legend(loc="best")

    drawdown_axis.fill_between(
        drawdown_pct.index,
        drawdown_pct.values,
        0,
        color="#c62828",
        alpha=0.28,
    )
    drawdown_axis.plot(
        drawdown_pct.index,
        drawdown_pct.values,
        color="#c62828",
        linewidth=1.2,
    )
    drawdown_axis.set_ylabel("Drawdown (%)")
    drawdown_axis.grid(True, alpha=0.25)

    option_axis.plot(
        option_close.index,
        option_close.values,
        color="#5e35b1",
        linewidth=1.4,
        label="Option close",
    )
    for trade in result.trade_returns:
        entry_index = option_close.index.get_indexer(
            [trade.entry_time], method="nearest"
        )[0]
        exit_index = option_close.index.get_indexer(
            [trade.exit_time], method="nearest"
        )[0]
        option_axis.scatter(
            option_close.index[entry_index],
            option_close.iloc[entry_index],
            marker="^",
            color="#2e7d32",
            s=65,
            label="Trade entry" if trade == result.trade_returns[0] else None,
            zorder=3,
        )
        option_axis.scatter(
            option_close.index[exit_index],
            option_close.iloc[exit_index],
            marker="v",
            color="#c62828",
            s=65,
            label="Trade exit" if trade == result.trade_returns[0] else None,
            zorder=3,
        )
    option_axis.set_ylabel("Option close ($)")
    option_axis.set_xlabel("Date (UTC)")
    option_axis.grid(True, alpha=0.25)
    option_axis.legend(loc="best")
    option_axis.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d"))

    figure.tight_layout()
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(destination, dpi=150, bbox_inches="tight")
    plt.close(figure)
    return destination
