"""Wire real providers + Telegram + SQLite into a LiveRunner."""
from __future__ import annotations
from dataclasses import dataclass
from src.core.config import AppConfig
from src.core.env import load_env_file
from src.live.live_runner import LiveRunner, Providers
from src.live.state_manager import StateManager
from src.notifications.delivery_queue import DeliveryWorker
from src.notifications.notification_manager import NotificationManager
from src.notifications.telegram import TelegramClient
from src.providers.ibkr import IBKRProvider
from src.providers.theta_data import ThetaDataProvider
from src.providers.yfinance_provider import YFinanceProvider


@dataclass
class Runtime:
    runner: LiveRunner
    state: StateManager
    worker: DeliveryWorker
    telegram: TelegramClient
    providers: Providers


def build_runtime(cfg: AppConfig, offline_root: str | None = None, env_file: str = ".env") -> Runtime:
    load_env_file(env_file)
    state = StateManager(cfg.live.db_path)
    tg = TelegramClient()
    prov = Providers(IBKRProvider(cfg.live.ibkr), ThetaDataProvider(cfg.live.theta), YFinanceProvider())
    nm = NotificationManager(state, cfg.live)
    worker = DeliveryWorker(state, tg, cfg.live)
    return Runtime(LiveRunner(cfg, state, prov, nm, worker, offline_root=offline_root), state, worker, tg, prov)
