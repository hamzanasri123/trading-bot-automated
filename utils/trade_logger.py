# utils/trade_logger.py
"""
Thread-safe SQLite trade journal with automatic directory creation,
strict column whitelisting, and graceful shutdown.
"""
import logging
import os
import sqlite3
import threading
from queue import Empty, Queue
from typing import Any, Dict, Set

ALLOWED_COLUMNS: Set[str] = {
    "event_type",
    "symbol",
    "platform_buy",
    "platform_sell",
    "volume",
    "buy_price",
    "sell_price",
    "fees_usd",
    "profit_usd",
    "profit_pct",
    "status",
    "buy_order_id",
    "sell_order_id",
    "details",
}


class TradeLogger:
    def __init__(self, db_path: str = "logs/trading_journal.db") -> None:
        self.db_path = db_path
        self.logger = logging.getLogger(self.__class__.__name__)
        self.queue: Queue = Queue()
        self._stop_event = threading.Event()

        parent_dir = os.path.dirname(self.db_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        self.conn = self._create_connection()
        self._init_db()

        self.worker_thread = threading.Thread(target=self._process_queue, daemon=True)
        self.worker_thread.start()
        self.logger.info(f"TradeLogger initialized. Database: {self.db_path}")

    def _create_connection(self):
        try:
            return sqlite3.connect(self.db_path, check_same_thread=False)
        except sqlite3.Error as e:
            self.logger.error(f"SQLite connection error: {e}")
            return None

    def _init_db(self) -> None:
        if not self.conn:
            return
        try:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                    event_type TEXT NOT NULL,
                    symbol TEXT,
                    platform_buy TEXT,
                    platform_sell TEXT,
                    volume REAL,
                    buy_price REAL,
                    sell_price REAL,
                    fees_usd REAL,
                    profit_usd REAL,
                    profit_pct REAL,
                    status TEXT,
                    buy_order_id TEXT,
                    sell_order_id TEXT,
                    details TEXT
                )
                """
            )
            self.conn.commit()
        except sqlite3.Error as e:
            self.logger.error(f"Error creating 'trades' table: {e}")

    def _process_queue(self) -> None:
        while not self._stop_event.is_set() or not self.queue.empty():
            try:
                item = self.queue.get(timeout=0.2)
            except Empty:
                continue
            try:
                self._insert_record(item)
            except Exception as e:
                self.logger.error(f"Error in TradeLogger worker: {e}")
            finally:
                self.queue.task_done()

    def _insert_record(self, record: Dict[str, Any]) -> None:
        if not self.conn:
            return
        filtered = {k: v for k, v in record.items() if k in ALLOWED_COLUMNS}
        if "event_type" not in filtered:
            filtered["event_type"] = "UNKNOWN"
        try:
            cursor = self.conn.cursor()
            columns = ", ".join(filtered.keys())
            placeholders = ", ".join("?" * len(filtered))
            sql = f"INSERT INTO trades ({columns}) VALUES ({placeholders})"
            cursor.execute(sql, tuple(filtered.values()))
            self.conn.commit()
        except sqlite3.Error as e:
            self.logger.error(f"SQLite insert error: {e}")

    def log_trade(self, **kwargs: Any) -> None:
        self.queue.put(kwargs)

    def flush(self) -> None:
        self.queue.join()

    def close(self) -> None:
        self._stop_event.set()
        self.queue.join()
        if self.worker_thread.is_alive():
            self.worker_thread.join(timeout=2.0)
        if self.conn:
            self.conn.close()
            self.conn = None
            self.logger.info("TradeLogger closed cleanly.")
