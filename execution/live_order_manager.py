# execution/live_order_manager.py
"""
Smart order execution manager with:
- Simulation mode (local virtual balances & realistic fills against live order books)
- Live / Testnet CCXT mode (exchange precision, IOC/limit execution, balance cache)
- Automatic anti-orphan-leg protection (hedges unhedged delta if only one leg fills)
- Accurate realized PnL calculation & SQLite trade logging
"""
import asyncio
import copy
import logging
import time
import uuid
from typing import Dict, Optional, Tuple

import ccxt.async_support as ccxt

from config import BotConfig
from engine.strategy_engine import ArbitrageOpportunity


class LiveOrderManager:
    def __init__(self, notifier, trade_logger, config: BotConfig) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.notifier = notifier
        self.trade_logger = trade_logger
        self.config = config

        self.exchanges: Dict[str, ccxt.Exchange] = {}
        self.fees: Dict[Tuple[str, str], Dict[str, float]] = {}
        self._balance_cache: Dict[str, Tuple[float, Dict[str, float]]] = {}
        self._sim_balances: Dict[str, Dict[str, float]] = copy.deepcopy(
            config.simulation_initial_balances
        )

    @property
    def is_simulation(self) -> bool:
        return self.config.simulation_mode

    async def initialize(self) -> None:
        if self.is_simulation:
            self.logger.info(
                "LiveOrderManager initialized in LOCAL SIMULATION mode (virtual balances, no real orders)."
            )
            for plat, fee_map in self.config.default_fees_pct.items():
                for sym in self.config.symbols:
                    self.fees[(plat, sym)] = dict(fee_map)
            return

        self.logger.info("Initializing LiveOrderManager with CCXT exchanges...")
        for name, keys in self.config.api_keys.items():
            api_key = keys.get("apiKey", "")
            secret = keys.get("secret", "")
            if not api_key or not secret or "YOUR" in api_key:
                self.logger.warning(f"Missing API credentials for {name}; skipping exchange.")
                continue
            try:
                ccxt_config = {
                    "apiKey": api_key,
                    "secret": secret,
                    "enableRateLimit": True,
                }
                if name == "OKX" and keys.get("password"):
                    ccxt_config["password"] = keys["password"]

                exchange_cls = getattr(ccxt, name.lower())
                instance = exchange_cls(ccxt_config)

                if self.config.paper_trading_mode:
                    self.logger.info(f"Paper Trading (Testnet) enabled for {name}.")
                    if name == "OKX":
                        instance.options["x-simulated-trading"] = "1"
                    if instance.has.get("test"):
                        instance.set_sandbox_mode(True)

                await instance.load_markets(reload=True)
                self.exchanges[name] = instance
                self.logger.info(f"Connected and synced markets for {name}.")

                for sym in self.config.symbols:
                    if sym in instance.markets:
                        market = instance.markets[sym]
                        maker_pct = float(market.get("maker") or 0.001) * 100.0
                        taker_pct = float(market.get("taker") or 0.001) * 100.0
                        self.fees[(name, sym)] = {"maker": maker_pct, "taker": taker_pct}
                        self.logger.info(
                            f"Fees {name} {sym}: Maker {maker_pct:.4f}%, Taker {taker_pct:.4f}%"
                        )
                    else:
                        self.logger.warning(f"Market {sym} not found on {name}; using default fees.")
            except Exception as e:
                self.logger.error(f"Failed to initialize {name}: {e}", exc_info=True)

    def get_fees(self, platform: str, symbol: Optional[str] = None) -> Dict[str, float]:
        if symbol and (platform, symbol) in self.fees:
            return self.fees[(platform, symbol)]
        return self.config.default_fees_pct.get(platform, {"maker": 0.10, "taker": 0.10})

    async def get_balance(self, platform: str, currency: str, use_cache: bool = True) -> Optional[float]:
        if self.is_simulation:
            return self._sim_balances.get(platform, {}).get(currency, 0.0)

        if platform not in self.exchanges:
            return None

        now = time.monotonic()
        if use_cache and platform in self._balance_cache:
            ts, cached = self._balance_cache[platform]
            if (now - ts) <= self.config.balance_cache_ttl_seconds:
                return float(cached.get(currency, 0.0))

        try:
            free_balances = await self.exchanges[platform].fetch_free_balance()
            self._balance_cache[platform] = (now, free_balances)
            return float(free_balances.get(currency, 0.0))
        except Exception as e:
            self.logger.error(f"Error fetching balance for {currency} on {platform}: {e}")
            return None

    def _invalidate_balance_cache(self, *platforms: str) -> None:
        for plat in platforms:
            self._balance_cache.pop(plat, None)

    def _format_order_values(
        self, platform: str, symbol: str, amount: float, price: Optional[float]
    ) -> Tuple[float, Optional[float]]:
        if self.is_simulation or platform not in self.exchanges:
            return amount, price
        ex = self.exchanges[platform]
        fmt_amount = float(ex.amount_to_precision(symbol, amount))
        fmt_price = float(ex.price_to_precision(symbol, price)) if price is not None else None
        return fmt_amount, fmt_price

    async def _place_ioc_limit_order(
        self, platform: str, symbol: str, side: str, amount: float, price: float
    ) -> Optional[dict]:
        if self.is_simulation:
            return self._simulate_order(platform, symbol, side, amount, price)

        if platform not in self.exchanges:
            self.logger.error(f"Platform {platform} not initialized.")
            return None

        try:
            fmt_amount, fmt_price = self._format_order_values(platform, symbol, amount, price)
            if fmt_amount <= 0:
                return None
            params = {"timeInForce": "IOC"}
            self.logger.info(
                f"[{platform}] Placing IOC LIMIT {side.upper()} {fmt_amount:.6f} {symbol} @ {fmt_price:.4f}"
            )
            order = await self.exchanges[platform].create_limit_order(
                symbol, side, fmt_amount, fmt_price, params
            )
            return order
        except Exception as e:
            self.logger.error(f"[{platform}] IOC LIMIT {side} order failed: {e}")
            await self.notifier.send_message(
                f"🔥 *ORDER FAILED* ({platform})\n{side.upper()} {amount:.6f} {symbol} @ {price:.4f}\n`{e}`"
            )
            return None

    async def _place_market_hedge(
        self, platform: str, symbol: str, side: str, amount: float, fallback_price: float
    ) -> Optional[dict]:
        """Emergency market order to flatten an unhedged orphan leg immediately."""
        if amount <= 1e-12:
            return None
        if self.is_simulation:
            # Apply 0.05% adverse slippage in simulation for realistic hedge cost
            adj_price = fallback_price * (1.0005 if side == "buy" else 0.9995)
            return self._simulate_order(platform, symbol, side, amount, adj_price)

        if platform not in self.exchanges:
            return None

        try:
            fmt_amount, _ = self._format_order_values(platform, symbol, amount, None)
            if fmt_amount <= 0:
                return None
            self.logger.warning(
                f"[{platform}] EMERGENCY HEDGE MARKET {side.upper()} {fmt_amount:.6f} {symbol}"
            )
            return await self.exchanges[platform].create_market_order(symbol, side, fmt_amount)
        except Exception as e:
            self.logger.critical(f"[{platform}] EMERGENCY HEDGE FAILED: {e}", exc_info=True)
            await self.notifier.send_message(
                f"🚨 *EMERGENCY HEDGE FAILED* ({platform})\nManual intervention required!\n"
                f"{side.upper()} {amount:.6f} {symbol}\n`{e}`"
            )
            return None

    def _simulate_order(
        self, platform: str, symbol: str, side: str, amount: float, price: float
    ) -> Optional[dict]:
        base, quote = symbol.split("/")
        fee_pct = self.get_fees(platform, symbol)["taker"]
        balances = self._sim_balances.setdefault(platform, {})

        if side == "buy":
            cost = amount * price
            fee_quote = cost * (fee_pct / 100.0)
            if balances.get(quote, 0.0) < (cost + fee_quote):
                return None
            balances[quote] = balances.get(quote, 0.0) - (cost + fee_quote)
            balances[base] = balances.get(base, 0.0) + amount
        else:
            if balances.get(base, 0.0) < amount:
                return None
            revenue = amount * price
            fee_quote = revenue * (fee_pct / 100.0)
            balances[base] = balances.get(base, 0.0) - amount
            balances[quote] = balances.get(quote, 0.0) + (revenue - fee_quote)

        return {
            "id": f"sim-{uuid.uuid4().hex[:10]}",
            "symbol": symbol,
            "side": side,
            "price": price,
            "average": price,
            "amount": amount,
            "filled": amount,
            "status": "closed",
        }

    async def execute_arbitrage(self, opp: ArbitrageOpportunity) -> dict:
        """
        Execute both legs concurrently using IOC limit orders at `worst_buy_price` / `worst_sell_price`.
        Inspects actual fills and immediately hedges any orphan/partial leg delta.
        """
        buy_order, sell_order = await asyncio.gather(
            self._place_ioc_limit_order(
                opp.buy_platform, opp.symbol, "buy", opp.volume, opp.worst_buy_price
            ),
            self._place_ioc_limit_order(
                opp.sell_platform, opp.symbol, "sell", opp.volume, opp.worst_sell_price
            ),
        )
        self._invalidate_balance_cache(opp.buy_platform, opp.sell_platform)

        filled_buy = float((buy_order or {}).get("filled") or 0.0)
        filled_sell = float((sell_order or {}).get("filled") or 0.0)
        avg_buy = float((buy_order or {}).get("average") or (buy_order or {}).get("price") or opp.vwap_buy)
        avg_sell = float((sell_order or {}).get("average") or (sell_order or {}).get("price") or opp.vwap_sell)
        buy_id = (buy_order or {}).get("id")
        sell_id = (sell_order or {}).get("id")

        buy_fee_rate = opp.buy_fee_pct / 100.0
        sell_fee_rate = opp.sell_fee_pct / 100.0

        # Case 1: Neither leg filled
        if filled_buy <= 1e-12 and filled_sell <= 1e-12:
            self.trade_logger.log_trade(
                event_type="TAKER_MISSED",
                symbol=opp.symbol,
                platform_buy=opp.buy_platform,
                platform_sell=opp.sell_platform,
                volume=0.0,
                buy_price=opp.worst_buy_price,
                sell_price=opp.worst_sell_price,
                fees_usd=0.0,
                profit_usd=0.0,
                profit_pct=0.0,
                status="UNFILLED",
                buy_order_id=buy_id,
                sell_order_id=sell_id,
                details="Neither leg filled (IOC expired or rejected).",
            )
            return {"success": False, "status": "UNFILLED", "realized_pnl_usd": 0.0}

        # Case 2: Matched volume + potential orphan leg delta
        matched_vol = min(filled_buy, filled_sell)
        delta = filled_buy - filled_sell  # > 0 means excess long (need to sell); < 0 means excess short (need to buy)

        realized_pnl = 0.0
        total_fees = 0.0
        status = "FILLED"
        details = "Both legs matched."

        if matched_vol > 1e-12:
            matched_cost = matched_vol * avg_buy
            matched_rev = matched_vol * avg_sell
            matched_fees = (matched_cost * buy_fee_rate) + (matched_rev * sell_fee_rate)
            total_fees += matched_fees
            realized_pnl += matched_rev - matched_cost - matched_fees

        if abs(delta) > 1e-9:
            status = "HEDGED_ORPHAN"
            if delta > 0:
                # Bought too much on buy_platform -> sell back on buy_platform to flatten immediately
                hedge_order = await self._place_market_hedge(
                    opp.buy_platform, opp.symbol, "sell", delta, avg_buy
                )
                hedge_price = float((hedge_order or {}).get("average") or avg_buy)
                hedge_cost = delta * avg_buy
                hedge_rev = delta * hedge_price
                hedge_fees = (hedge_cost * buy_fee_rate) + (hedge_rev * buy_fee_rate)
                total_fees += hedge_fees
                realized_pnl += hedge_rev - hedge_cost - hedge_fees
                details = f"Orphan buy delta {delta:.6f} hedged on {opp.buy_platform} @ {hedge_price:.4f}"
            else:
                # Sold too much on sell_platform -> buy back on sell_platform to flatten immediately
                abs_delta = abs(delta)
                hedge_order = await self._place_market_hedge(
                    opp.sell_platform, opp.symbol, "buy", abs_delta, avg_sell
                )
                hedge_price = float((hedge_order or {}).get("average") or avg_sell)
                hedge_rev = abs_delta * avg_sell
                hedge_cost = abs_delta * hedge_price
                hedge_fees = (hedge_rev * sell_fee_rate) + (hedge_cost * sell_fee_rate)
                total_fees += hedge_fees
                realized_pnl += hedge_rev - hedge_cost - hedge_fees
                details = f"Orphan sell delta {abs_delta:.6f} hedged on {opp.sell_platform} @ {hedge_price:.4f}"

            self._invalidate_balance_cache(opp.buy_platform, opp.sell_platform)
            await self.notifier.send_message(
                f"⚠️ *ORPHAN LEG HEDGED* ({opp.symbol})\n{details}\nNet PnL: `${realized_pnl:+.4f}`"
            )

        notional = max(filled_buy * avg_buy, filled_sell * avg_sell, 1e-9)
        realized_pct = (realized_pnl / notional) * 100.0

        self.trade_logger.log_trade(
            event_type="TAKER_ARB" if status == "FILLED" else "HEDGED_ARB",
            symbol=opp.symbol,
            platform_buy=opp.buy_platform,
            platform_sell=opp.sell_platform,
            volume=max(filled_buy, filled_sell),
            buy_price=avg_buy,
            sell_price=avg_sell,
            fees_usd=total_fees,
            profit_usd=realized_pnl,
            profit_pct=realized_pct,
            status=status,
            buy_order_id=buy_id,
            sell_order_id=sell_id,
            details=details,
        )

        if status == "FILLED":
            mode_tag = "[SIM]" if self.is_simulation else "[LIVE]"
            await self.notifier.send_message(
                f"✅ *{mode_tag} Arbitrage Executed* ({opp.symbol})\n"
                f"Buy {opp.buy_platform} @ `{avg_buy:.4f}` → Sell {opp.sell_platform} @ `{avg_sell:.4f}`\n"
                f"Vol: `{matched_vol:.6f}` | Net PnL: `${realized_pnl:+.4f}` (`{realized_pct:+.4f}%`)"
            )

        return {
            "success": status == "FILLED",
            "status": status,
            "matched_volume": matched_vol,
            "realized_pnl_usd": realized_pnl,
            "realized_pnl_pct": realized_pct,
            "buy_order_id": buy_id,
            "sell_order_id": sell_id,
        }

    async def close_all(self) -> None:
        self.logger.info("Closing all exchange connections...")
        for name, instance in self.exchanges.items():
            try:
                await instance.close()
                self.logger.info(f"Closed connection to {name}.")
            except Exception as e:
                self.logger.error(f"Error closing {name}: {e}")
