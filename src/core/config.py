"""Typed, validated configuration loaded from YAML (single source of truth for all thresholds)."""
from __future__ import annotations
from pathlib import Path
from typing import Literal
import yaml
from pydantic import BaseModel, Field, model_validator


class DataConfig(BaseModel):
    root: str = "data/offline"
    compiled_dir_pattern: str = "{symbol}_Compiled"
    underlying_file: str = "{symbol}_underlying_1m.parquet"
    option_volume_file: str = "{symbol}_option_volume_1m.parquet"
    contracts_file: str = "{symbol}_contracts.parquet"
    bar_label: Literal["start", "end"] = "start"


class MarketConfig(BaseModel):
    timezone: str = "America/New_York"
    session_open: str = "09:30"
    session_close: str = "16:00"


class IndicatorConfig(BaseModel):
    ema_periods: list[int] = [9, 21, 50]
    market_ema_periods: list[int] = [20, 50]
    rsi_period: int = 14
    adx_period: int = 14
    atr_period: int = 14
    hv_period: int = 20
    rvol_lookback_sessions: int = 20
    rvol_min_sessions: int = 10


class EntryConfig(BaseModel):
    minimum_adx: float = 20
    bullish_rsi: float = 50
    bearish_rsi: float = 50
    minimum_rvol: float = 1.5
    opening_range_minutes: int = 15
    rvol_missing_policy: Literal["reject", "skip_check"] = "reject"
    last_entry_time: str = "15:30"


class StrategyConfig(BaseModel):
    name: str
    version: str
    timeframes: dict[str, str]
    indicators: IndicatorConfig = IndicatorConfig()
    entry: EntryConfig = EntryConfig()


class OptionsConfig(BaseModel):
    minimum_dte: int = 7
    maximum_dte: int = 30
    preferred_delta: float = 0.55
    minimum_delta: float = 0.45
    maximum_delta: float = 0.65
    minimum_open_interest: int = 500
    minimum_volume: int = 100
    maximum_spread_percentage: float = 0.10
    maximum_quote_age_seconds: int = 5
    # --- substitutes for fields the compiled dataset does not contain (bid/ask, open interest) ---
    oi_filter_enabled: bool = False            # no open interest in data
    spread_filter_enabled: bool = False        # no bid/ask in data
    max_trade_staleness_minutes: int = 5       # stands in for quote age: last trade must be this recent
    minimum_trade_count: int = 10              # cumulative trades today (proxy for liquidity)
    recent_range_max_pct: float = 0.30         # (high-low)/vwap over staleness window (spread PROXY)
    max_iv: float = 3.0
    min_option_price: float = 0.20
    preferred_dte: int = 14
    ranking_weights: dict[str, float] = {"delta": 0.5, "range": 0.15, "volume": 0.2, "dte": 0.1, "iv": 0.05}

    @model_validator(mode="after")
    def _check(self):
        if not (self.minimum_delta <= self.preferred_delta <= self.maximum_delta):
            raise ValueError("delta bounds must satisfy min <= preferred <= max")
        if self.minimum_dte > self.maximum_dte:
            raise ValueError("minimum_dte > maximum_dte")
        return self


class RiskConfig(BaseModel):
    risk_per_trade: float = Field(0.005, gt=0, le=0.05)
    maximum_daily_loss: float = 0.015
    maximum_weekly_loss: float = 0.03
    maximum_open_risk: float = 0.02
    maximum_positions: int = 3
    maximum_positions_per_underlying: int = 1
    maximum_option_loss_percentage: float = 0.30
    first_target_r: float = 1.5
    second_target_r: float = 2.5
    first_target_exit_percentage: float = 0.5
    allow_overnight: bool = False
    stop_atr_multiple: float = 0.5
    trail_atr_multiple: float = 1.5
    max_holding_minutes: int = 180
    session_cutoff_time: str = "15:55"
    exit_on_regime_flip: bool = True
    consecutive_loss_limit: int = 3
    cooldown_minutes: int = 60
    max_drawdown_threshold: float = 0.15
    max_open_risk_per_group: float = 0.01
    max_positions_per_group: int = 1
    correlation_groups: dict[str, list[str]] = {}


class ExecutionConfig(BaseModel):
    """Bar-based fill model (dataset has trade bars only, NO quotes). Not a quote replay."""
    entry_basis: Literal["open", "vwap", "close", "high"] = "vwap"
    exit_basis: Literal["open", "vwap", "close", "low"] = "vwap"
    slippage_pct: float = 0.03
    min_slippage_abs: float = 0.02
    commission_per_contract: float = 0.65
    max_fill_delay_minutes: int = 5
    mark_basis: Literal["close", "vwap"] = "close"


class BacktestConfig(BaseModel):
    initial_capital: float = 100000.0
    start: str | None = None
    end: str | None = None
    output_dir: str = "outputs/backtests"
    processed_dir: str = "data/processed"


class InstrumentSpecs(BaseModel):
    default_multiplier: int = 100          # ASSUMPTION: confirm against real contract specs
    multiplier_overrides: dict[str, int] = {}
    risk_free_rate: float = 0.04           # ASSUMPTION: constant rate, no curve in dataset
    default_dividend_yield: float = 0.0    # ASSUMPTION
    dividend_yield_overrides: dict[str, float] = {}
    expiry_time_et: str = "16:00"
    expiry_time_overrides: dict[str, str] = {}


class ThetaConfig(BaseModel):
    base_url: str = "http://127.0.0.1:25503"
    timeout_seconds: float = 20.0
    max_retries: int = 3
    strike_range: int = 15
    max_dte: int = 35
    symbol_map: dict[str, str] = {}      # e.g. {"SPX": "SPXW"} if your plan lists weeklies under another root
    retry_backoff_seconds: float = 1.0
    history_venue: str = "utp_cta"       # consolidated (matches IBKR consolidated bars); nqb = Nasdaq Basic subset only
    rate_symbol: str = "SOFR"
    history_chunk_days: int = 25            # multi-day requests are limited to ~1 month


class IBKRConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 7499
    client_id: int = 101
    market_data_type: int = 1          # 1 live, 2 frozen, 3 delayed, 4 delayed-frozen
    connect_timeout_seconds: float = 15.0
    account: str | None = None            # None = first managed account
    stream_bars: bool = True              # keepUpToDate subscriptions: no repeated historical requests (pacing-safe)


class NotifyToggles(BaseModel):
    approved_signal: bool = True
    signal_invalidated: bool = True
    signal_expired: bool = False
    risk_lockout: bool = True
    provider_disconnected: bool = True
    data_stale: bool = True
    startup: bool = True
    shutdown: bool = True
    daily_summary: bool = False
    rejected_opportunity: bool = False
    level_events: bool = True


class LiveConfig(BaseModel):
    order_execution_enabled: bool = False
    telegram_enabled: bool = True
    automatic_signal_delivery: bool = True
    notify_rejected_signals: bool = False
    signal_deduplication_enabled: bool = True
    dedupe_minutes: int = 120
    signal_cooldown_minutes: int = 30
    signal_validity_minutes: int = 30
    data_stale_action: Literal["halt_signals", "skip_symbol"] = "halt_signals"
    telegram_retry_attempts: int = 5
    telegram_backoff_base_seconds: float = 2.0
    telegram_backoff_max_seconds: float = 300.0
    telegram_recovery_max_age_minutes: int = 30
    bar_close_delay_seconds: int = 8
    max_underlying_age_seconds: int = 120
    trading_window_start: str = "09:35"
    trading_window_end: str = "15:30"
    account_equity: float = 100000.0
    db_path: str = "data/live/state.sqlite"
    bar_cache_dir: str = "data/live/bars"
    warmup_days: int = 90
    reconcile_tolerance_bps: float = 15.0
    count_signals_as_estimated_exposure: bool = True
    infra_event_cooldown_minutes: int = 15
    message_template_path: str | None = None
    symbols: list[str] | None = None
    invalidate_on_regime_change: bool = True
    warmup_sessions: int = 30                      # completed sessions of 1m history built from ThetaData/IBKR (no offline files needed)
    history_source: Literal["thetadata", "ibkr", "auto"] = "auto"
    offline_history_root: str | None = None        # OPTIONAL extra history; the live bot does not depend on it
    min_session_coverage: float = 0.90
    use_ibkr_account: bool = True                  # read-only: NetLiquidation + positions drive risk limits
    events_path: str | None = "config/events.yaml"
    event_source_ibkr_wsh: bool = True
    require_event_source: bool = False
    block_on_level_mismatch: bool = True
    level_mismatch_tolerance: float = 0.0015
    volume_scale_policy: Literal["auto", "none"] = "auto"
    use_provider_rate_and_dividends: bool = True
    signal_quote_stale_seconds: int = 180
    warmup_gap_source: Literal["yfinance", "ibkr"] = "yfinance"
    max_gap_days: int = 7
    extra_closures: list[str] = []
    early_closes: dict[str, str] = {}
    log_dir: str = "outputs/logs"
    log_level: str = "INFO"
    notifications: NotifyToggles = NotifyToggles()
    theta: ThetaConfig = ThetaConfig()
    ibkr: IBKRConfig = IBKRConfig()

    @model_validator(mode="after")
    def _safe(self):
        if self.order_execution_enabled:
            raise ValueError("order_execution_enabled must remain false: this build never places broker orders")
        return self


class DteStopProfile(BaseModel):
    name: str
    min_dte: int
    max_dte: int
    atr_multiplier: float = Field(gt=0)
    structure_buffer: float = Field(ge=0)
    max_loss_pct: float = Field(gt=0, lt=1)


def _default_stop_profiles() -> list[DteStopProfile]:
    return [
        DteStopProfile(name="0 DTE", min_dte=0, max_dte=0, atr_multiplier=1.5, structure_buffer=0.25, max_loss_pct=0.35),
        DteStopProfile(name="1-3 DTE", min_dte=1, max_dte=3, atr_multiplier=1.5, structure_buffer=0.25, max_loss_pct=0.30),
        DteStopProfile(name="4-10 DTE", min_dte=4, max_dte=10, atr_multiplier=2.0, structure_buffer=0.50, max_loss_pct=0.25),
        DteStopProfile(name="11-20 DTE", min_dte=11, max_dte=20, atr_multiplier=2.25, structure_buffer=0.50, max_loss_pct=0.22),
        DteStopProfile(name="21-45 DTE", min_dte=21, max_dte=45, atr_multiplier=2.5, structure_buffer=0.50, max_loss_pct=0.20),
    ]


class StopLossConfig(BaseModel):
    atr_period: int = 14
    swing_lookback: int = 2
    default_tick_size: float = Field(0.01, gt=0)
    tick_size_overrides: dict[str, float] = {}
    profiles: list[DteStopProfile] = Field(default_factory=_default_stop_profiles)


class TargetsConfig(BaseModel):
    multipliers: list[float] = [1.0, 1.5, 2.0, 3.0]


class AppConfig(BaseModel):
    live: LiveConfig = LiveConfig()
    execution: ExecutionConfig = ExecutionConfig()
    backtest: BacktestConfig = BacktestConfig()
    specs: InstrumentSpecs = InstrumentSpecs()
    stop_loss: StopLossConfig = StopLossConfig()
    targets: TargetsConfig = TargetsConfig()
    data: DataConfig
    market: MarketConfig
    strategy: StrategyConfig
    options: OptionsConfig
    risk: RiskConfig
    instruments: dict[str, list[str]]
    regime_references: list[str]

    @property
    def symbols(self) -> list[str]:
        return [s for group in self.instruments.values() for s in group]


def _load(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_config(config_dir: str | Path = "config") -> AppConfig:
    d = Path(config_dir)
    settings, strat, risk, uni = (_load(d / f) for f in
                                  ("settings.yaml", "strategy.yaml", "risk.yaml", "universe.yaml"))
    return AppConfig(
        data=settings["data"], market=settings["market"],
        strategy=strat["strategy"], options=strat["options"], risk=risk["risk"],
        instruments=uni["instruments"], regime_references=uni["regime_references"],
        execution=settings.get("execution", {}), backtest=settings.get("backtest", {}),
        specs=uni.get("specs", {}),
        stop_loss=risk.get("stop_loss", {}),
        targets=risk.get("targets", {}),
    )
