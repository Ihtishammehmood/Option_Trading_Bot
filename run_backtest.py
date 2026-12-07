import configparser
from pathlib import Path

from backtesting import (
    BacktestConfig,
    DailyUpsideLaunchOptionProxy,
    load_option_market_data,
    run_backtest,
)
from backtesting.plotting import save_backtest_plot

ROOT = Path(__file__).resolve().parent
source = ROOT / "backtesting_data" / "AAPL_options_daily_backtest.csv"
bot_config = configparser.ConfigParser(
    inline_comment_prefixes=("#", ";"),
    interpolation=None,
)
if not bot_config.read(ROOT / "config" / "bot.cfg", encoding="utf-8"):
    raise FileNotFoundError("could not load config/bot.cfg")

data = load_option_market_data(source)
contract = "AAPL260821C00310000"
bars = data.option_bars(contract)
underlying_bars = data.underlying_bars("AAPL")
strategy_params = {
    "underlying_feed_name": "AAPL_UNDERLYING",
    "atr_period": bot_config.getint("indicators", "atr_period"),
    "volume_period": bot_config.getint("indicators", "volume_avg_daily"),
    "range_atr_mult": bot_config.getfloat("filter.06", "range_atr_mult"),
    "close_pos_min": bot_config.getfloat("filter.06", "close_pos_min"),
    "volume_mult": bot_config.getfloat("filter.06", "volume_mult"),
    "premium_stop_pct": bot_config.getfloat(
        "v27_contracts", "atm_premium_stop_pct"
    ),
    "premium_target_r": bot_config.getfloat("risk", "target2_r"),
}

result = run_backtest(
    bars,
    DailyUpsideLaunchOptionProxy,
    BacktestConfig(
        initial_cash=25_000,
        commission_rate=0.001,
        contract_multiplier=100,
        stake=100,
        risk_per_trade_pct=2.0,
        max_position_pct=10.0,
        max_daily_loss_pct=3.0,
        max_drawdown_pct=15.0,
    ),
    symbol=contract,
    additional_feeds={"AAPL_UNDERLYING": underlying_bars},
    strategy_params=strategy_params,
)
plot_path = save_backtest_plot(
    result,
    bars,
    ROOT / "backtesting_data" / ("%s_backtest.png" % contract),
    title="AAPL daily proxy backtest - %s" % contract,
)

print("Strategy: daily bot filter 06 proxy (not full live pipeline)")
print("Contract:", contract)
print("Bars:", len(bars))
print(
    "Risk limits: 2.0% equity/trade, 10.0% max position, "
    "3.0% daily loss, 15.0% max drawdown (provisional)"
)
print("Closed trades:", result.closed_trades)
print("Win rate: %.2f%%" % result.win_rate_pct)
print("Total return: %.2f%%" % result.total_return_pct)
print("Maximum drawdown: %.2f%%" % result.maximum_drawdown_pct)
print("Maximum daily loss: %.2f%%" % result.maximum_daily_loss_pct)
print("Entries rejected by risk sizing:", result.risk_rejections)
print("Backtest graph:", plot_path)
if result.risk_halted:
    print("New entries halted:", result.risk_halt_reason)
for trade in result.trade_returns:
    print(
        "%s -> %s: %.2f%% ($%.2f)"
        % (trade.entry_time, trade.exit_time, trade.return_pct, trade.net_pnl)
    )