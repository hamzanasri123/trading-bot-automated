# tests/test_execution_and_logging.py
import sqlite3
import pytest

from config import BotConfig
from engine.data_engine import DataEngine
from engine.risk_manager import RiskManager
from engine.strategy_engine import ArbitrageOpportunity, StrategyEngine
from execution.live_order_manager import LiveOrderManager
from utils.notifier import Notifier
from utils.trade_logger import TradeLogger


@pytest.mark.asyncio
async def test_end_to_end_simulation_execution_and_sqlite_logging(tmp_path):
    db_path = str(tmp_path / "journal.db")
    cfg = BotConfig(
        paper_trading_mode=True,
        simulation_mode=True,
        symbols=["ETH/USDC", "SOL/USDC"],
        max_trade_size_usd=15.0,
        min_trade_size_usd=5.0,
        min_net_profit_pct=0.08,
        min_net_profit_usd=0.02,
        slippage_buffer_pct=0.02,
    )
    de = DataEngine()
    de.process_snapshot("Binance", "ETH/USDC", [["2998", "5"]], [["3000", "5"]])
    de.process_snapshot("OKX", "ETH/USDC", [["3030", "5"]], [["3032", "5"]])

    notifier = Notifier("", "")
    trade_logger = TradeLogger(db_path=db_path)
    om = LiveOrderManager(notifier, trade_logger, cfg)
    await om.initialize()

    rm = RiskManager(
        max_daily_loss_usd=cfg.max_daily_loss_usd,
        max_consecutive_errors=cfg.max_consecutive_errors,
        cooldown_seconds=cfg.cooldown_seconds,
        min_trade_size_usd=cfg.min_trade_size_usd,
        max_trade_size_usd=cfg.max_trade_size_usd,
    )
    engine = StrategyEngine(de, om, rm, notifier, cfg)

    init_binance_usdc = await om.get_balance("Binance", "USDC")
    init_okx_eth = await om.get_balance("OKX", "ETH")

    result = await engine.evaluate_and_execute_once()
    trade_logger.close()

    assert result is not None
    assert result["success"] is True
    assert result["status"] == "FILLED"
    assert result["realized_pnl_usd"] > 0
    assert rm.daily_pnl_usd == pytest.approx(result["realized_pnl_usd"])

    # Verify virtual balances updated properly
    after_binance_usdc = await om.get_balance("Binance", "USDC")
    after_okx_eth = await om.get_balance("OKX", "ETH")
    assert after_binance_usdc < init_binance_usdc
    assert after_okx_eth < init_okx_eth

    # Verify SQLite row written with exact schema
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT event_type, symbol, platform_buy, platform_sell, status, profit_usd FROM trades"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "TAKER_ARB"
    assert rows[0][1] == "ETH/USDC"
    assert rows[0][2] == "Binance"
    assert rows[0][3] == "OKX"
    assert rows[0][4] == "FILLED"
    assert rows[0][5] > 0


@pytest.mark.asyncio
async def test_orphan_leg_triggers_automatic_hedge(tmp_path):
    db_path = str(tmp_path / "orphan.db")
    cfg = BotConfig(paper_trading_mode=True, simulation_mode=True, symbols=["SOL/USDC"])
    notifier = Notifier("", "")
    trade_logger = TradeLogger(db_path=db_path)
    om = LiveOrderManager(notifier, trade_logger, cfg)
    await om.initialize()

    # Force sell leg failure (0 SOL on OKX) while buy leg succeeds on Binance
    om._sim_balances["OKX"]["SOL"] = 0.0
    start_binance_sol = om._sim_balances["Binance"]["SOL"]

    opp = ArbitrageOpportunity(
        symbol="SOL/USDC",
        buy_platform="Binance",
        sell_platform="OKX",
        volume=0.1,
        vwap_buy=150.0,
        vwap_sell=152.0,
        worst_buy_price=150.0,
        worst_sell_price=152.0,
        buy_cost_usd=15.0,
        sell_revenue_usd=15.2,
        total_fees_usd=0.03,
        slippage_buffer_usd=0.003,
        net_profit_usd=0.167,
        net_profit_pct=1.11,
        buy_fee_pct=0.10,
        sell_fee_pct=0.10,
    )

    result = await om.execute_arbitrage(opp)
    trade_logger.close()

    assert result["status"] == "HEDGED_ORPHAN"
    assert result["success"] is False
    # Exposure on Binance SOL must be flattened back to starting inventory!
    assert om._sim_balances["Binance"]["SOL"] == pytest.approx(start_binance_sol, abs=1e-9)
    # Realized PnL reflects the hedge cost (negative)
    assert result["realized_pnl_usd"] < 0

    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT event_type, status, details FROM trades").fetchone()
    assert row[0] == "HEDGED_ARB"
    assert row[1] == "HEDGED_ORPHAN"
    assert "Orphan buy delta" in row[2]
