# tests/test_strategy_and_risk.py
import datetime
import pytest

from config import BotConfig
from engine.data_engine import DataEngine
from engine.risk_manager import RiskManager
from engine.strategy_engine import StrategyEngine, evaluate_orderbook_arbitrage
from execution.live_order_manager import LiveOrderManager
from utils.notifier import Notifier
from utils.trade_logger import TradeLogger


def test_depth_walk_calculates_exact_vwap_and_worst_prices():
    # Buy asks across 2 levels, sell bids across 2 levels
    asks = [(100.0, 0.05), (100.2, 0.20)]  # level 1 = $5, level 2 = $20.04
    bids = [(101.0, 0.08), (100.8, 0.20)]  # level 1 = $8.08, level 2 = $20.16

    opp = evaluate_orderbook_arbitrage(
        symbol="SOL/USDC",
        buy_platform="Binance",
        sell_platform="OKX",
        asks_to_buy=asks,
        bids_to_sell=bids,
        buy_fee_pct=0.10,
        sell_fee_pct=0.10,
        max_size_usd=15.0,
        min_size_usd=5.0,
        slippage_buffer_pct=0.02,
    )
    assert opp is not None
    # Should sweep level 1 (0.05 @ 100.0 = $5.00) + part of level 2 (~0.0998 @ 100.2 = $10.00)
    assert pytest.approx(opp.buy_cost_usd, rel=1e-6) == 15.0
    assert opp.worst_buy_price == 100.2
    assert opp.worst_sell_price == 100.8
    assert opp.net_profit_usd > 0
    assert opp.net_profit_pct > 0.4


def test_depth_walk_stops_before_unprofitable_level():
    # Level 1 profitable (100 -> 101), Level 2 unprofitable after fees (100.9 -> 101.0)
    asks = [(100.0, 0.10), (100.9, 1.0)]
    bids = [(101.0, 1.0)]

    opp = evaluate_orderbook_arbitrage(
        symbol="SOL/USDC",
        buy_platform="Binance",
        sell_platform="OKX",
        asks_to_buy=asks,
        bids_to_sell=bids,
        buy_fee_pct=0.10,
        sell_fee_pct=0.10,
        max_size_usd=50.0,
        min_size_usd=5.0,
        slippage_buffer_pct=0.02,
    )
    assert opp is not None
    # Must stop strictly after level 1 (0.10 volume)
    assert pytest.approx(opp.volume, rel=1e-9) == 0.10
    assert opp.worst_buy_price == 100.0


def test_multi_pair_prioritizes_highest_profit_opportunity(tmp_path):
    cfg = BotConfig(
        paper_trading_mode=True,
        simulation_mode=True,
        symbols=["BTC/USDC", "ETH/USDC", "SOL/USDC"],
        max_trade_size_usd=15.0,
        min_trade_size_usd=5.0,
        min_net_profit_pct=0.05,
        min_net_profit_usd=0.01,
        slippage_buffer_pct=0.02,
    )
    de = DataEngine()
    # BTC/USDC: small 0.4% spread
    de.process_snapshot("Binance", "BTC/USDC", [["50000", "1"]], [["50010", "1"]])
    de.process_snapshot("OKX", "BTC/USDC", [["50220", "1"]], [["50230", "1"]])
    # ETH/USDC: big 1.5% spread (highest profit!)
    de.process_snapshot("Binance", "ETH/USDC", [["2995", "10"]], [["3000", "10"]])
    de.process_snapshot("OKX", "ETH/USDC", [["3045", "10"]], [["3050", "10"]])
    # SOL/USDC: no arbitrage
    de.process_snapshot("Binance", "SOL/USDC", [["150", "10"]], [["150.5", "10"]])
    de.process_snapshot("OKX", "SOL/USDC", [["150.1", "10"]], [["150.4", "10"]])

    notifier = Notifier("", "")
    logger = TradeLogger(db_path=str(tmp_path / "test.db"))
    om = LiveOrderManager(notifier, logger, cfg)
    rm = RiskManager(
        max_daily_loss_usd=cfg.max_daily_loss_usd,
        max_consecutive_errors=cfg.max_consecutive_errors,
        cooldown_seconds=cfg.cooldown_seconds,
        min_trade_size_usd=cfg.min_trade_size_usd,
        max_trade_size_usd=cfg.max_trade_size_usd,
    )
    engine = StrategyEngine(de, om, rm, notifier, cfg)

    opps = engine.scan_all_opportunities()
    logger.close()

    assert len(opps) == 2
    assert opps[0].symbol == "ETH/USDC"
    assert opps[1].symbol == "BTC/USDC"
    assert opps[0].net_profit_usd > opps[1].net_profit_usd


def test_risk_manager_kill_switch_cooldown_and_balance_capping():
    rm = RiskManager(
        max_daily_loss_usd=5.0,
        max_consecutive_errors=3,
        cooldown_seconds=2.0,
        min_trade_size_usd=5.0,
        max_trade_size_usd=15.0,
    )

    # Per-symbol cooldown does not block other symbols
    rm.mark_execution_start("BTC/USDC")
    assert not rm.can_trade("BTC/USDC", now=100.0)
    assert rm.can_trade("ETH/USDC", now=100.0)
    rm.mark_execution_end("BTC/USDC", now=100.0)
    assert not rm.can_trade("BTC/USDC", now=101.0)
    assert rm.can_trade("BTC/USDC", now=102.1)

    # Balance capping respects available balances
    capped = rm.compute_affordable_volume(
        desired_volume=1.0,
        worst_buy_price=10.0,
        buy_fee_pct=0.10,
        buy_quote_balance=8.0,  # allows ~0.795 units ($7.95 >= $5 min)
        sell_base_balance=2.0,
    )
    assert 0.78 < capped < 0.80

    # Rejects if balance leaves less than min_trade_size_usd
    too_small = rm.compute_affordable_volume(
        desired_volume=1.0,
        worst_buy_price=10.0,
        buy_fee_pct=0.10,
        buy_quote_balance=3.0,
        sell_base_balance=2.0,
    )
    assert too_small == 0.0

    # Daily loss kill switch triggers when cumulative PnL <= -max_daily_loss_usd
    rm.record_trade_result(-2.5, success=True)
    assert not rm.kill_switch_active
    rm.record_trade_result(-2.6, success=True)
    assert rm.kill_switch_active
    assert not rm.can_trade("ETH/USDC", now=200.0)

    # UTC day rollover resets daily_pnl_usd
    tomorrow = datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=1)
    rm._maybe_reset_daily_stats(now_utc=tomorrow)
    assert rm.daily_pnl_usd == 0.0
