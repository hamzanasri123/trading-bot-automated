# engine/risk_manager.py
"""
Centralized risk controls:
- Daily realized loss kill-switch (auto-resets at UTC midnight)
- Consecutive execution error circuit breaker
- Per-symbol cooldowns and concurrency locks
- Pre-trade balance verification and safe volume capping
"""
import datetime
import logging
import time
from typing import Dict, Optional, Set


class RiskManager:
    def __init__(
        self,
        max_daily_loss_usd: float = 5.0,
        max_consecutive_errors: int = 5,
        cooldown_seconds: float = 2.0,
        min_trade_size_usd: float = 5.0,
        max_trade_size_usd: float = 15.0,
    ) -> None:
        self.max_daily_loss_usd = max_daily_loss_usd
        self.max_consecutive_errors = max_consecutive_errors
        self.cooldown_seconds = cooldown_seconds
        self.min_trade_size_usd = min_trade_size_usd
        self.max_trade_size_usd = max_trade_size_usd

        self.daily_pnl_usd: float = 0.0
        self.consecutive_errors: int = 0
        self.kill_switch_active: bool = False
        self.kill_switch_reason: Optional[str] = None

        self._current_day_utc: datetime.date = datetime.datetime.now(datetime.timezone.utc).date()
        self._symbol_cooldown_until: Dict[str, float] = {}
        self._in_flight_symbols: Set[str] = set()
        self.logger = logging.getLogger(self.__class__.__name__)

    def _maybe_reset_daily_stats(self, now_utc: Optional[datetime.date] = None) -> None:
        today = now_utc or datetime.datetime.now(datetime.timezone.utc).date()
        if today != self._current_day_utc:
            self.logger.info(
                f"UTC day rolled over ({self._current_day_utc} -> {today}). "
                f"Resetting daily PnL (was ${self.daily_pnl_usd:.4f})."
            )
            self._current_day_utc = today
            self.daily_pnl_usd = 0.0

    def can_trade(self, symbol: str, now: Optional[float] = None) -> bool:
        self._maybe_reset_daily_stats()
        if self.kill_switch_active:
            return False
        if symbol in self._in_flight_symbols:
            return False
        now_ts = time.monotonic() if now is None else now
        cooldown_until = self._symbol_cooldown_until.get(symbol, 0.0)
        return now_ts >= cooldown_until

    def mark_execution_start(self, symbol: str) -> None:
        self._in_flight_symbols.add(symbol)

    def mark_execution_end(self, symbol: str, now: Optional[float] = None) -> None:
        self._in_flight_symbols.discard(symbol)
        now_ts = time.monotonic() if now is None else now
        self._symbol_cooldown_until[symbol] = now_ts + self.cooldown_seconds

    def record_trade_result(self, realized_pnl_usd: float, success: bool) -> None:
        self._maybe_reset_daily_stats()
        self.daily_pnl_usd += realized_pnl_usd

        if success:
            self.consecutive_errors = 0
        else:
            self.consecutive_errors += 1
            self.logger.warning(
                f"Execution error recorded ({self.consecutive_errors}/{self.max_consecutive_errors})."
            )

        if self.daily_pnl_usd <= -self.max_daily_loss_usd:
            self.trigger_kill_switch(
                f"Daily loss limit reached: ${self.daily_pnl_usd:.4f} <= -${self.max_daily_loss_usd:.2f}"
            )
        elif self.consecutive_errors >= self.max_consecutive_errors:
            self.trigger_kill_switch(
                f"Circuit breaker tripped: {self.consecutive_errors} consecutive execution errors."
            )

    def trigger_kill_switch(self, reason: str) -> None:
        if not self.kill_switch_active:
            self.kill_switch_active = True
            self.kill_switch_reason = reason
            self.logger.critical(f"KILL SWITCH ACTIVATED: {reason}")

    def compute_affordable_volume(
        self,
        desired_volume: float,
        worst_buy_price: float,
        buy_fee_pct: float,
        buy_quote_balance: Optional[float],
        sell_base_balance: Optional[float],
    ) -> float:
        """
        Cap desired volume by available quote balance on the buy exchange (including fee buffer)
        and available base balance on the sell exchange, and enforce max/min USD bounds.
        Returns 0.0 if trade cannot meet `min_trade_size_usd`.
        """
        if desired_volume <= 0 or worst_buy_price <= 0:
            return 0.0
        if buy_quote_balance is None or sell_base_balance is None:
            return 0.0
        if buy_quote_balance <= 0 or sell_base_balance <= 0:
            return 0.0

        # Leave a 1% safety margin on quote balance for fees & minor rounding
        fee_multiplier = 1.0 + (buy_fee_pct / 100.0) + 0.005
        max_vol_from_quote = buy_quote_balance / (worst_buy_price * fee_multiplier)
        max_vol_from_cap = self.max_trade_size_usd / worst_buy_price

        capped_volume = min(desired_volume, max_vol_from_quote, sell_base_balance, max_vol_from_cap)
        if capped_volume * worst_buy_price < self.min_trade_size_usd:
            return 0.0
        return capped_volume
