# CSV outputs (per run folder `outputs/backtests/run_YYYY_MM_DD_NNN[_tag]/`)
Column lists are defined once in `src/backtesting/csv_logger.py::SCHEMAS` (tests assert headers match).
signals, rejected_signals, orders, trades, open_positions, equity_curve, portfolio_metrics, risk_events, data_quality,
performance_summary, ticker_performance, breakdown_<ticker|instrument_type|option_type|expiration_bucket|delta_bucket|market_regime|entry_type|exit_reason|month|year>,
report.md, equity_curve.png, run_metadata.json (config hash, versions, data file sizes/mtimes).
Additions beyond the spec: signals (+entry_type, breakout_level, option_last_price, greeks_method); orders (+purpose);
trades (+option_type, instrument_type, dte_at_entry, delta_at_entry, market_regime, entry_type).
`option_bid/ask/mid` are written as "UNAVAILABLE" (dataset has no quotes).
Metric conventions: Sharpe/Sortino from daily marked equity, rf=0, sqrt(252); CAGR only if span >= 1 year; exposure = share of 5m
bars with an open position; gross_pnl is at executed (slippage-inclusive) prices, net_pnl also deducts commissions; r_multiple = net / (qty x mult x entry x 30%).
