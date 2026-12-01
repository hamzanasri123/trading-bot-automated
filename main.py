# main.py
"""
Main entry point for the smart opportunistic multi-pair arbitrage bot.
"""
import asyncio
import logging
import signal

from config import BotConfig
from connectors.binance_connector import BinanceConnector
from connectors.okx_connector import OkxConnector
from engine.data_engine import DataEngine
from engine.risk_manager import RiskManager
from engine.strategy_engine import StrategyEngine
from execution.live_order_manager import LiveOrderManager
from utils.notifier import Notifier
from utils.trade_logger import TradeLogger

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)-20s - %(levelname)-8s - %(message)s",
)


async def main_bot(config: BotConfig | None = None) -> None:
    cfg = config or BotConfig()
    cfg.validate()

    shutdown_event = asyncio.Event()
    notifier = Notifier(token=cfg.telegram_token, chat_id=cfg.telegram_chat_id)
    trade_logger = TradeLogger()
    risk_manager = RiskManager(
        max_daily_loss_usd=cfg.max_daily_loss_usd,
        max_consecutive_errors=cfg.max_consecutive_errors,
        cooldown_seconds=cfg.cooldown_seconds,
        min_trade_size_usd=cfg.min_trade_size_usd,
        max_trade_size_usd=cfg.max_trade_size_usd,
    )

    mode_label = (
        "LOCAL SIMULATION"
        if cfg.simulation_mode
        else ("PAPER TRADING (Testnet)" if cfg.paper_trading_mode else "LIVE TRADING")
    )
    logging.info(f"Starting Opportunistic Arbitrage Bot | Mode: {mode_label} | Symbols: {cfg.symbols}")

    await notifier.start_worker()
    order_manager = LiveOrderManager(notifier=notifier, trade_logger=trade_logger, config=cfg)
    await order_manager.initialize()

    # Log initial balances across all configured currencies
    currencies = sorted({c for sym in cfg.symbols for c in sym.split("/")})
    platforms = (
        list(cfg.simulation_initial_balances.keys())
        if order_manager.is_simulation
        else list(order_manager.exchanges.keys())
    )
    logging.info("--- Initial Balance Check ---")
    for platform in platforms:
        for currency in currencies:
            bal = await order_manager.get_balance(platform, currency, use_cache=False)
            if bal is not None:
                logging.info(f"[{platform}] Available {currency}: {bal:.6f}")
    logging.info("-----------------------------")

    data_engine = DataEngine()
    strategy_engine = StrategyEngine(
        data_engine=data_engine,
        order_manager=order_manager,
        risk_manager=risk_manager,
        notifier=notifier,
        config=cfg,
    )

    binance_connector = BinanceConnector(
        data_engine=data_engine, symbols=cfg.symbols, paper_mode=cfg.paper_trading_mode
    )
    okx_connector = OkxConnector(
        data_engine=data_engine, symbols=cfg.symbols, paper_mode=cfg.paper_trading_mode
    )

    tasks = [
        asyncio.create_task(binance_connector.run(), name="binance_connector"),
        asyncio.create_task(okx_connector.run(), name="okx_connector"),
        asyncio.create_task(strategy_engine.run(), name="strategy_engine"),
    ]

    await notifier.send_message(
        f"🤖 *Arbitrage Bot Started*\nMode: `{mode_label}`\nPairs: `{', '.join(cfg.symbols)}`"
    )

    loop = asyncio.get_running_loop()

    def handle_shutdown_signal() -> None:
        logging.warning("Shutdown signal received. Initiating graceful shutdown...")
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, handle_shutdown_signal)
        except NotImplementedError:
            pass

    try:
        await shutdown_event.wait()
    finally:
        logging.info("Shutting down bot tasks and connections...")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await order_manager.close_all()
        await notifier.stop_worker()
        trade_logger.close()
        logging.info("Bot shut down cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(main_bot())
    except KeyboardInterrupt:
        logging.info("Bot stopped by user.")
