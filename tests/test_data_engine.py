# tests/test_data_engine.py
import json

from connectors.binance_connector import BinanceConnector
from connectors.okx_connector import OkxConnector
from engine.data_engine import DataEngine, OrderBook


def test_orderbook_snapshot_and_deltas():
    book = OrderBook()
    assert not book.is_valid(max_age_seconds=5.0)

    book.apply_snapshot(
        bids=[["100.0", "1.5"], ["99.5", "2.0"], ["99.0", "5.0"]],
        asks=[["100.5", "1.0"], ["101.0", "3.0"]],
        last_update_id=10,
        timestamp=1000.0,
    )
    assert book.is_valid(max_age_seconds=5.0, now=1002.0)
    assert book.get_bids(2) == [(100.0, 1.5), (99.5, 2.0)]
    assert book.get_asks(2) == [(100.5, 1.0), (101.0, 3.0)]

    # Apply delta: delete 100.0 bid, add 100.2 bid, update 100.5 ask
    book.apply_delta(
        bids=[["100.0", "0"], ["100.2", "0.8"]],
        asks=[["100.5", "2.5"]],
        update_id=11,
        timestamp=1003.0,
    )
    assert book.best_bid() == (100.2, 0.8)
    assert book.best_ask() == (100.5, 2.5)
    assert book.last_update_id == 11


def test_orderbook_rejects_stale_and_crossed_books():
    book = OrderBook()
    book.apply_snapshot(
        bids=[["100.0", "1.0"]],
        asks=[["101.0", "1.0"]],
        timestamp=100.0,
    )
    # Stale after 2.5s
    assert book.is_valid(max_age_seconds=2.5, now=102.0)
    assert not book.is_valid(max_age_seconds=2.5, now=103.0)

    # Crossed book (best_bid >= best_ask)
    book.apply_delta(bids=[["101.0", "1.0"]], asks=[], timestamp=103.0)
    assert not book.is_valid(max_age_seconds=2.5, now=103.1)


def test_data_engine_invalidation_and_valid_lookup():
    de = DataEngine()
    de.process_snapshot("Binance", "ETH/USDC", [["3000", "2"]], [["3001", "2"]])
    de.process_snapshot("OKX", "ETH/USDC", [["3005", "2"]], [["3006", "2"]])

    valid = de.get_valid_books_for_symbol("ETH/USDC", max_age_seconds=5.0)
    assert set(valid.keys()) == {"Binance", "OKX"}

    de.invalidate_platform("Binance")
    valid_after = de.get_valid_books_for_symbol("ETH/USDC", max_age_seconds=5.0)
    assert set(valid_after.keys()) == {"OKX"}


def test_binance_connector_sequence_gap_detection():
    de = DataEngine()
    conn = BinanceConnector(de, symbols=["BTC/USDC", "ETH/USDC"])
    de.process_snapshot("Binance", "BTC/USDC", [["50000", "1"]], [["50010", "1"]], last_update_id=100)

    # Stale event (u <= 100) is ignored without error
    assert conn._handle_depth_message(
        {"stream": "btcusdc@depth@100ms", "data": {"U": 95, "u": 100, "b": [], "a": []}}
    )
    assert de.order_books[("Binance", "BTC/USDC")].last_update_id == 100

    # Valid contiguous event (U <= 101, u > 100)
    assert conn._handle_depth_message(
        {"stream": "btcusdc@depth@100ms", "data": {"U": 101, "u": 105, "b": [["50001", "2"]], "a": []}}
    )
    assert de.order_books[("Binance", "BTC/USDC")].last_update_id == 105
    assert de.order_books[("Binance", "BTC/USDC")].best_bid() == (50001.0, 2.0)

    # Sequence gap (U > 106) invalidates book and returns False
    assert not conn._handle_depth_message(
        {"stream": "btcusdc@depth@100ms", "data": {"U": 110, "u": 112, "b": [], "a": []}}
    )
    assert not de.order_books[("Binance", "BTC/USDC")].is_synced


def test_okx_connector_snapshot_and_update():
    de = DataEngine()
    conn = OkxConnector(de, symbols=["SOL/USDC"])

    snapshot_msg = json.dumps(
        {
            "arg": {"channel": "books", "instId": "SOL-USDC"},
            "action": "snapshot",
            "data": [{"bids": [["150.0", "10"]], "asks": [["150.5", "10"]], "seqId": 1}],
        }
    )
    conn._handle_message(snapshot_msg)
    book = de.order_books[("OKX", "SOL/USDC")]
    assert book.is_synced
    assert book.best_bid() == (150.0, 10.0)

    update_msg = json.dumps(
        {
            "arg": {"channel": "books", "instId": "SOL-USDC"},
            "action": "update",
            "data": [{"bids": [["150.2", "5"]], "asks": [], "seqId": 2}],
        }
    )
    conn._handle_message(update_msg)
    assert book.best_bid() == (150.2, 5.0)
