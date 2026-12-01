# engine/strategy_engine.py
"""
Smart opportunistic multi-pair arbitrage strategy engine.
Scans all configured symbols across all synced exchange order books, computes exact
depth-walked net profit (including fees & slippage buffer), prioritizes the highest-value
opportunity, verifies real balances, and dispatches atomic execution.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from config import BotConfig
from engine.data_engine import DataEngine, OrderBook
from engine.risk_manager import RiskManager


@dataclass(frozen=True)
class ArbitrageOpportunity:
    symbol: str
    buy_platform: str
    sell_platform: str
    volume: float
    vwap_buy: float
    vwap_sell: float
    worst_buy_price: float
    worst_sell_price: float
    buy_cost_usd: float
    sell_revenue_usd: float
    total_fees_usd: float
    slippage_buffer_usd: float
    net_profit_usd: float
    net_profit_pct: float
    buy_fee_pct: float
    sell_fee_pct: float


def evaluate_orderbook_arbitrage(
    symbol: str,
    buy_platform: str,
    sell_platform: str,
    asks_to_buy: Sequence[Tuple[float, float]],
    bids_to_sell: Sequence[Tuple[float, float]],
    buy_fee_pct: float,
    sell_fee_pct: float,
    max_size_usd: float,
    min_size_usd: float = 0.0,
    slippage_buffer_pct: float = 0.0,
    max_volume: Optional[float] = None,
) -> Optional[ArbitrageOpportunity]:
    """
    Walk top levels of `asks_to_buy` and `bids_to_sell` to compute the exact realizable
    arbitrage volume, VWAP prices, worst limit prices required to sweep those levels,
    and net profit after fees and slippage buffer.
    """
    if not asks_to_buy or not bids_to_sell or max_size_usd <= 0:
        return None
    if max_volume is not None and max_volume <= 0:
        return None

    buy_qtys = [float(q) for _, q in asks_to_buy]
    sell_qtys = [float(q) for _, q in bids_to_sell]

    volume_traded = 0.0
    buy_cost = 0.0
    sell_revenue = 0.0
    worst_buy_price = 0.0
    worst_sell_price = float("inf")

    buy_idx = 0
    sell_idx = 0
    buy_fee_rate = buy_fee_pct / 100.0
    sell_fee_rate = sell_fee_pct / 100.0
    slippage_rate = slippage_buffer_pct / 100.0

    while buy_idx < len(asks_to_buy) and sell_idx < len(bids_to_sell):
        buy_price = float(asks_to_buy[buy_idx][0])
        sell_price = float(bids_to_sell[sell_idx][0])

        if buy_price <= 0 or sell_price <= 0 or buy_price >= sell_price:
            break

        # Marginal profitability check BEFORE taking this level
        unit_net = (
            sell_price * (1.0 - sell_fee_rate)
            - buy_price * (1.0 + buy_fee_rate)
            - buy_price * slippage_rate
        )
        if unit_net <= 0:
            break

        remaining_usd = max_size_usd - buy_cost
        if remaining_usd <= 1e-9:
            break

        max_vol_by_usd = remaining_usd / buy_price
        max_vol_by_cap = (max_volume - volume_traded) if max_volume is not None else float("inf")
        if max_vol_by_cap <= 1e-12:
            break

        vol = min(buy_qtys[buy_idx], sell_qtys[sell_idx], max_vol_by_usd, max_vol_by_cap)
        if vol <= 1e-12:
            break

        volume_traded += vol
        buy_cost += vol * buy_price
        sell_revenue += vol * sell_price
        worst_buy_price = max(worst_buy_price, buy_price)
        worst_sell_price = min(worst_sell_price, sell_price)

        buy_qtys[buy_idx] -= vol
        sell_qtys[sell_idx] -= vol

        if buy_qtys[buy_idx] <= 1e-12:
            buy_idx += 1
        if sell_qtys[sell_idx] <= 1e-12:
            sell_idx += 1

    if volume_traded <= 1e-12 or buy_cost < min_size_usd:
        return None

    total_fees = (buy_cost * buy_fee_rate) + (sell_revenue * sell_fee_rate)
    slippage_cost = buy_cost * slippage_rate
    net_profit_usd = sell_revenue - buy_cost - total_fees - slippage_cost
    if net_profit_usd <= 0:
        return None

    net_profit_pct = (net_profit_usd / buy_cost) * 100.0
    return ArbitrageOpportunity(
        symbol=symbol,
        buy_platform=buy_platform,
        sell_platform=sell_platform,
        volume=volume_traded,
        vwap_buy=buy_cost / volume_traded,
        vwap_sell=sell_revenue / volume_traded,
        worst_buy_price=worst_buy_price,
        worst_sell_price=worst_sell_price,
        buy_cost_usd=buy_cost,
        sell_revenue_usd=sell_revenue,
        total_fees_usd=total_fees,
        slippage_buffer_usd=slippage_cost,
        net_profit_usd=net_profit_usd,
        net_profit_pct=net_profit_pct,
        buy_fee_pct=buy_fee_pct,
        sell_fee_pct=sell_fee_pct,
    )


class StrategyEngine:
    def __init__(
        self,
        data_engine: DataEngine,
        order_manager,
        risk_manager: RiskManager,
        notifier,
        config: BotConfig,
    ) -> None:
        self.data_engine = data_engine
        self.order_manager = order_manager
        self.risk_manager = risk_manager
        self.notifier = notifier
        self.config = config
        self.logger = logging.getLogger(self.__class__.__name__)
        self._last_status_log_ts: float = 0.0
        self._status_log_interval: float = 15.0
        self._kill_switch_notified: bool = False

    def scan_all_opportunities(self, now: Optional[float] = None) -> List[ArbitrageOpportunity]:
        """
        Scan every configured symbol across all valid exchange pairs in both directions,
        and return profitable opportunities sorted by highest net profit USD first.
        """
        now_ts = time.monotonic() if now is None else now
        opportunities: List[ArbitrageOpportunity] = []
        depth = self.config.orderbook_depth_levels

        for symbol in self.config.symbols:
            if not self.risk_manager.can_trade(symbol, now=now_ts):
                continue

            valid_books: Dict[str, OrderBook] = self.data_engine.get_valid_books_for_symbol(
                symbol, max_age_seconds=self.config.orderbook_max_age_seconds, now=now_ts
            )
            if len(valid_books) < 2:
                continue

            platforms = list(valid_books.keys())
            for i in range(len(platforms)):
                for j in range(i + 1, len(platforms)):
                    plat_a, plat_b = platforms[i], platforms[j]
                    book_a, book_b = valid_books[plat_a], valid_books[plat_b]

                    for buy_plat, buy_book, sell_plat, sell_book in (
                        (plat_a, book_a, plat_b, book_b),
                        (plat_b, book_b, plat_a, book_a),
                    ):
                        # Fast O(1) pre-filter on top-of-book before walking depth
                        best_ask = buy_book.best_ask()
                        best_bid = sell_book.best_bid()
                        if not best_ask or not best_bid or best_ask[0] >= best_bid[0]:
                            continue

                        buy_fee_pct = self.order_manager.get_fees(buy_plat, symbol)["taker"]
                        sell_fee_pct = self.order_manager.get_fees(sell_plat, symbol)["taker"]

                        opp = evaluate_orderbook_arbitrage(
                            symbol=symbol,
                            buy_platform=buy_plat,
                            sell_platform=sell_plat,
                            asks_to_buy=buy_book.get_asks(depth),
                            bids_to_sell=sell_book.get_bids(depth),
                            buy_fee_pct=buy_fee_pct,
                            sell_fee_pct=sell_fee_pct,
                            max_size_usd=self.config.max_trade_size_usd,
                            min_size_usd=self.config.min_trade_size_usd,
                            slippage_buffer_pct=self.config.slippage_buffer_pct,
                        )
                        if (
                            opp is not None
                            and opp.net_profit_pct >= self.config.min_net_profit_pct
                            and opp.net_profit_usd >= self.config.min_net_profit_usd
                        ):
                            opportunities.append(opp)

        # Opportunistic prioritization: highest expected net USD profit first, then % profit
        opportunities.sort(key=lambda o: (o.net_profit_usd, o.net_profit_pct), reverse=True)
        return opportunities

    async def evaluate_and_execute_once(self) -> Optional[dict]:
        """Run one scan cycle and execute the highest-priority feasible opportunity."""
        if self.risk_manager.kill_switch_active:
            if not self._kill_switch_notified:
                self._kill_switch_notified = True
                await self.notifier.send_message(
                    f"🛑 *KILL SWITCH ACTIVATED*\nReason: {self.risk_manager.kill_switch_reason}"
                )
            return None

        opportunities = self.scan_all_opportunities()
        if not opportunities:
            return None

        for opp in opportunities:
            if not self.risk_manager.can_trade(opp.symbol):
                continue

            base_currency, quote_currency = opp.symbol.split("/")
            buy_quote_bal, sell_base_bal = await asyncio.gather(
                self.order_manager.get_balance(opp.buy_platform, quote_currency),
                self.order_manager.get_balance(opp.sell_platform, base_currency),
            )

            affordable_volume = self.risk_manager.compute_affordable_volume(
                desired_volume=opp.volume,
                worst_buy_price=opp.worst_buy_price,
                buy_fee_pct=opp.buy_fee_pct,
                buy_quote_balance=buy_quote_bal,
                sell_base_balance=sell_base_bal,
            )
            if affordable_volume <= 0:
                self.logger.debug(
                    f"Skipping {opp.symbol} ({opp.buy_platform}->{opp.sell_platform}): "
                    f"insufficient balance ({opp.buy_platform} {quote_currency}={buy_quote_bal}, "
                    f"{opp.sell_platform} {base_currency}={sell_base_bal})."
                )
                continue

            # Recompute exact opportunity if volume was capped by balance
            final_opp = opp
            if affordable_volume < opp.volume * 0.999999:
                buy_book = self.data_engine.order_books.get((opp.buy_platform, opp.symbol))
                sell_book = self.data_engine.order_books.get((opp.sell_platform, opp.symbol))
                if not buy_book or not sell_book:
                    continue
                recomputed = evaluate_orderbook_arbitrage(
                    symbol=opp.symbol,
                    buy_platform=opp.buy_platform,
                    sell_platform=opp.sell_platform,
                    asks_to_buy=buy_book.get_asks(self.config.orderbook_depth_levels),
                    bids_to_sell=sell_book.get_bids(self.config.orderbook_depth_levels),
                    buy_fee_pct=opp.buy_fee_pct,
                    sell_fee_pct=opp.sell_fee_pct,
                    max_size_usd=self.config.max_trade_size_usd,
                    min_size_usd=self.config.min_trade_size_usd,
                    slippage_buffer_pct=self.config.slippage_buffer_pct,
                    max_volume=affordable_volume,
                )
                if (
                    recomputed is None
                    or recomputed.net_profit_pct < self.config.min_net_profit_pct
                    or recomputed.net_profit_usd < self.config.min_net_profit_usd
                ):
                    continue
                final_opp = recomputed

            # Execute highest-priority feasible opportunity
            self.logger.info(
                f"[OPPORTUNITY] {final_opp.symbol} | Buy {final_opp.buy_platform} @ <= {final_opp.worst_buy_price:.4f} "
                f"-> Sell {final_opp.sell_platform} @ >= {final_opp.worst_sell_price:.4f} | "
                f"Vol: {final_opp.volume:.6f} | Est. Net: ${final_opp.net_profit_usd:.4f} ({final_opp.net_profit_pct:.4f}%)"
            )
            self.risk_manager.mark_execution_start(final_opp.symbol)
            try:
                result = await self.order_manager.execute_arbitrage(final_opp)
                self.risk_manager.record_trade_result(
                    realized_pnl_usd=result.get("realized_pnl_usd", 0.0),
                    success=result.get("success", False),
                )
                return result
            finally:
                self.risk_manager.mark_execution_end(final_opp.symbol)

        return None

    def _log_market_snapshot(self) -> None:
        lines = ["--- Market Snapshot ---"]
        for symbol in self.config.symbols:
            valid_books = self.data_engine.get_valid_books_for_symbol(
                symbol, max_age_seconds=self.config.orderbook_max_age_seconds
            )
            parts = []
            for plat, book in sorted(valid_books.items()):
                bid = book.best_bid()
                ask = book.best_ask()
                if bid and ask:
                    parts.append(f"{plat}: {bid[0]:.4f}/{ask[0]:.4f}")
            summary = " | ".join(parts) if parts else "waiting for synced order books..."
            lines.append(f"  {symbol}: {summary}")
        lines.append(
            f"  Daily PnL: ${self.risk_manager.daily_pnl_usd:+.4f} | "
            f"Kill-Switch: {'ACTIVE' if self.risk_manager.kill_switch_active else 'OFF'}"
        )
        self.logger.info("\n".join(lines))

    async def run(self) -> None:
        self.logger.info(
            f"StrategyEngine started for symbols={self.config.symbols} "
            f"(min_profit={self.config.min_net_profit_pct}%, max_size=${self.config.max_trade_size_usd})."
        )
        while True:
            try:
                now = time.monotonic()
                if now - self._last_status_log_ts >= self._status_log_interval:
                    self._log_market_snapshot()
                    self._last_status_log_ts = now

                await self.evaluate_and_execute_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"Unexpected error in StrategyEngine loop: {e}", exc_info=True)
            await asyncio.sleep(self.config.loop_interval_seconds)
