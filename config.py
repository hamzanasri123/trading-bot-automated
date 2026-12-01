# config.py
"""
Centralized configuration loaded strictly from environment variables / .env.
No secrets are ever hardcoded in source control.
"""
import os
from dataclasses import dataclass, field
from typing import Dict, List

from dotenv import load_dotenv

load_dotenv()


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _get_symbols(name: str, default: List[str]) -> List[str]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return list(default)
    symbols = [s.strip().upper() for s in raw.split(",") if s.strip()]
    return symbols or list(default)


@dataclass(frozen=True)
class BotConfig:
    # Execution mode
    paper_trading_mode: bool = field(default_factory=lambda: _get_bool("PAPER_TRADING_MODE", True))
    simulation_mode: bool = field(default_factory=lambda: _get_bool("SIMULATION_MODE", True))

    # Multi-pair universe
    symbols: List[str] = field(
        default_factory=lambda: _get_symbols("TRADING_SYMBOLS", ["BTC/USDC", "ETH/USDC", "SOL/USDC"])
    )

    # Risk & profit guardrails
    max_trade_size_usd: float = field(default_factory=lambda: _get_float("MAX_TRADE_SIZE_USD", 15.0))
    min_trade_size_usd: float = field(default_factory=lambda: _get_float("MIN_TRADE_SIZE_USD", 5.0))
    min_net_profit_pct: float = field(default_factory=lambda: _get_float("MIN_NET_PROFIT_PCT", 0.08))
    min_net_profit_usd: float = field(default_factory=lambda: _get_float("MIN_NET_PROFIT_USD", 0.02))
    slippage_buffer_pct: float = field(default_factory=lambda: _get_float("SLIPPAGE_BUFFER_PCT", 0.02))
    orderbook_max_age_seconds: float = field(
        default_factory=lambda: _get_float("ORDERBOOK_MAX_AGE_SECONDS", 2.5)
    )
    max_daily_loss_usd: float = field(default_factory=lambda: _get_float("MAX_DAILY_LOSS_USD", 5.0))
    max_consecutive_errors: int = field(default_factory=lambda: _get_int("MAX_CONSECUTIVE_ERRORS", 5))
    cooldown_seconds: float = field(default_factory=lambda: _get_float("COOLDOWN_SECONDS", 2.0))
    loop_interval_seconds: float = field(default_factory=lambda: _get_float("LOOP_INTERVAL_SECONDS", 0.1))
    orderbook_depth_levels: int = field(default_factory=lambda: _get_int("ORDERBOOK_DEPTH_LEVELS", 15))
    balance_cache_ttl_seconds: float = field(
        default_factory=lambda: _get_float("BALANCE_CACHE_TTL_SECONDS", 3.0)
    )

    # Credentials (loaded from env only)
    api_keys: Dict[str, Dict[str, str]] = field(
        default_factory=lambda: {
            "Binance": {
                "apiKey": os.getenv("BINANCE_API_KEY", ""),
                "secret": os.getenv("BINANCE_API_SECRET", ""),
            },
            "OKX": {
                "apiKey": os.getenv("OKX_API_KEY", ""),
                "secret": os.getenv("OKX_API_SECRET", ""),
                "password": os.getenv("OKX_API_PASSWORD", ""),
            },
        }
    )

    # Telegram notifications
    telegram_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", ""))

    # Virtual starting balances for local simulation mode
    simulation_initial_balances: Dict[str, Dict[str, float]] = field(
        default_factory=lambda: {
            "Binance": {"USDC": 500.0, "BTC": 0.01, "ETH": 0.25, "SOL": 5.0},
            "OKX": {"USDC": 500.0, "BTC": 0.01, "ETH": 0.25, "SOL": 5.0},
        }
    )

    # Default fees (%) used in simulation mode or fallback
    default_fees_pct: Dict[str, Dict[str, float]] = field(
        default_factory=lambda: {
            "Binance": {"maker": 0.10, "taker": 0.10},
            "OKX": {"maker": 0.08, "taker": 0.10},
        }
    )

    def validate(self) -> None:
        if not self.symbols:
            raise ValueError("TRADING_SYMBOLS must contain at least one symbol.")
        for sym in self.symbols:
            if "/" not in sym:
                raise ValueError(f"Invalid symbol format '{sym}'. Expected 'BASE/QUOTE' (e.g. BTC/USDC).")
        if self.min_trade_size_usd <= 0 or self.max_trade_size_usd < self.min_trade_size_usd:
            raise ValueError("Invalid trade size bounds: require 0 < min_trade_size_usd <= max_trade_size_usd.")
        if self.max_daily_loss_usd <= 0:
            raise ValueError("max_daily_loss_usd must be positive.")
        if self.orderbook_max_age_seconds <= 0:
            raise ValueError("orderbook_max_age_seconds must be positive.")


# Default module-level instance and backwards-compatible constants
CONFIG = BotConfig()
PAPER_TRADING_MODE = CONFIG.paper_trading_mode
SIMULATION_MODE = CONFIG.simulation_mode
SYMBOLS = CONFIG.symbols
API_KEYS = CONFIG.api_keys
TELEGRAM_TOKEN = CONFIG.telegram_token
TELEGRAM_CHAT_ID = CONFIG.telegram_chat_id
MAX_TRADE_SIZE_USD = CONFIG.max_trade_size_usd