"""Incremental CSV audit logs (flushed per write so interrupted runs keep their trail)."""
from __future__ import annotations
import csv, json
from pathlib import Path

SCHEMAS = {
 "signals": "timestamp signal_id strategy_version underlying_symbol direction signal_type timeframe market_regime underlying_price ema_9 ema_21 ema_50 vwap rsi_14 adx_14 atr_14 rvol pdh pdl opening_range_high opening_range_low selected_contract expiration strike option_type option_bid option_ask option_mid delta gamma theta vega implied_volatility quote_timestamp signal_status entry_type breakout_level option_last_price greeks_method underlying_stop_loss premium_stop_loss initial_risk tp1 tp2 tp3 tp4 dte_profile stop_calculation_status stop_calculation_method".split(),
 "rejected_signals": "timestamp underlying_symbol direction rejection_stage rejection_reason rejected_contract underlying_price market_regime risk_check_result".split(),
 "orders": "order_id signal_id timestamp underlying_symbol contract_symbol side quantity requested_price execution_price commission slippage execution_status rejection_reason purpose".split(),
 "trades": "trade_id signal_id underlying_symbol option_contract direction expiration strike entry_timestamp exit_timestamp entry_premium exit_premium quantity contract_multiplier gross_pnl net_pnl commission slippage maximum_risk return_percentage r_multiple holding_period entry_reason exit_reason option_type instrument_type dte_at_entry delta_at_entry market_regime entry_type".split(),
 "open_positions": "timestamp underlying_symbol contract_symbol quantity entry_price mark_price market_value unrealized_pnl".split(),
 "equity_curve": "timestamp cash position_value portfolio_equity realized_pnl unrealized_pnl daily_pnl cumulative_pnl drawdown drawdown_percentage open_positions".split(),
 "portfolio_metrics": "date start_equity end_equity daily_return trades_closed open_risk".split(),
 "risk_events": "timestamp event_type symbol detail".split(),
 "data_quality": "timestamp symbol issue count".split(),
}


class RunLogger:
    def __init__(self, parent: str | Path, tag: str = ""):
        parent = Path(parent); parent.mkdir(parents=True, exist_ok=True)
        from datetime import date
        stem = f"run_{date.today():%Y_%m_%d}"
        n = 1
        while (parent / f"{stem}_{n:03d}{tag}").exists():
            n += 1
        self.dir = parent / f"{stem}_{n:03d}{tag}"
        self.dir.mkdir()
        self._fh, self._w = {}, {}
        for name, cols in SCHEMAS.items():
            fh = open(self.dir / f"{name}.csv", "w", newline="", encoding="utf-8")
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore", restval="")
            w.writeheader(); fh.flush()
            self._fh[name], self._w[name] = fh, w

    def write(self, name: str, row: dict):
        self._w[name].writerow(row); self._fh[name].flush()

    def metadata(self, d: dict):
        (self.dir / "run_metadata.json").write_text(json.dumps(d, indent=2, default=str))

    def close(self):
        for fh in self._fh.values():
            fh.close()
