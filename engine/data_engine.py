# engine/data_engine.py
"""
Real-time synchronized OrderBook and multi-symbol DataEngine.
Ensures order books are fresh, synced via snapshot + delta, and never crossed.
"""
import asyncio
import logging
import time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sortedcontainers import SortedDict


class OrderBook:
    def __init__(self) -> None:
        self.bids: SortedDict = SortedDict()
        self.asks: SortedDict = SortedDict()
        self.last_update_ts: float = 0.0
        self.last_update_id: Optional[int] = None
        self.is_synced: bool = False

    def apply_snapshot(
        self,
        bids: Iterable[Sequence],
        asks: Iterable[Sequence],
        last_update_id: Optional[int] = None,
        timestamp: Optional[float] = None,
    ) -> None:
        """Atomically replace the entire order book from a fresh snapshot."""
        new_bids = SortedDict()
        for item in bids:
            price, qty = float(item[0]), float(item[1])
            if price > 0 and qty > 0:
                new_bids[price] = qty

        new_asks = SortedDict()
        for item in asks:
            price, qty = float(item[0]), float(item[1])
            if price > 0 and qty > 0:
                new_asks[price] = qty

        self.bids = new_bids
        self.asks = new_asks
        self.last_update_id = last_update_id
        self.is_synced = True
        self.last_update_ts = time.monotonic() if timestamp is None else timestamp

    def apply_delta(
        self,
        bids: Iterable[Sequence],
        asks: Iterable[Sequence],
        update_id: Optional[int] = None,
        timestamp: Optional[float] = None,
    ) -> None:
        """Apply incremental price-level updates (qty == 0 deletes level)."""
        for item in bids:
            price, qty = float(item[0]), float(item[1])
            if qty <= 0:
                self.bids.pop(price, None)
            elif price > 0:
                self.bids[price] = qty

        for item in asks:
            price, qty = float(item[0]), float(item[1])
            if qty <= 0:
                self.asks.pop(price, None)
            elif price > 0:
                self.asks[price] = qty

        if update_id is not None:
            self.last_update_id = update_id
        self.last_update_ts = time.monotonic() if timestamp is None else timestamp

    def invalidate(self) -> None:
        """Mark the book as unsynced (e.g., on WebSocket disconnect or sequence gap)."""
        self.is_synced = False

    def get_bids(self, n: int) -> List[Tuple[float, float]]:
        """Return top `n` bids sorted from highest price to lowest."""
        if n <= 0 or not self.bids:
            return []
        items = self.bids.items()
        total = len(items)
        start = max(0, total - n)
        return list(reversed(items[start:total]))

    def get_asks(self, n: int) -> List[Tuple[float, float]]:
        """Return top `n` asks sorted from lowest price to highest."""
        if n <= 0 or not self.asks:
            return []
        items = self.asks.items()
        end = min(n, len(items))
        return list(items[0:end])

    def best_bid(self) -> Optional[Tuple[float, float]]:
        if not self.bids:
            return None
        return self.bids.peekitem(-1)

    def best_ask(self) -> Optional[Tuple[float, float]]:
        if not self.asks:
            return None
        return self.asks.peekitem(0)

    def is_valid(self, max_age_seconds: float, now: Optional[float] = None) -> bool:
        """
        Verify the book is synced, non-empty, not crossed (best_bid < best_ask),
        and updated within `max_age_seconds`.
        """
        if not self.is_synced or not self.bids or not self.asks:
            return False
        now_ts = time.monotonic() if now is None else now
        if (now_ts - self.last_update_ts) > max_age_seconds:
            return False
        best_b = self.bids.peekitem(-1)[0]
        best_a = self.asks.peekitem(0)[0]
        return best_b < best_a


class DataEngine:
    def __init__(self) -> None:
        self.order_books: Dict[Tuple[str, str], OrderBook] = {}
        self.logger = logging.getLogger(self.__class__.__name__)

    def get_or_create_book(self, platform: str, symbol: str) -> OrderBook:
        key = (platform, symbol)
        book = self.order_books.get(key)
        if book is None:
            book = OrderBook()
            self.order_books[key] = book
            self.logger.info(f"Order book initialized for {platform} {symbol}.")
        return book

    def process_snapshot(
        self,
        platform: str,
        symbol: str,
        bids: Iterable[Sequence],
        asks: Iterable[Sequence],
        last_update_id: Optional[int] = None,
    ) -> None:
        try:
            book = self.get_or_create_book(platform, symbol)
            book.apply_snapshot(bids, asks, last_update_id=last_update_id)
        except Exception as e:
            self.logger.error(f"Error applying snapshot for {platform} {symbol}: {e}", exc_info=True)

    def process_update(self, packaged_data: dict) -> None:
        try:
            platform = packaged_data["platform"]
            symbol = packaged_data["symbol"]
            data = packaged_data["data"]
            is_snapshot = packaged_data.get("is_snapshot", False)
            update_id = packaged_data.get("update_id")

            bids_data = data.get("bids", data.get("b"))
            asks_data = data.get("asks", data.get("a"))
            if bids_data is None or asks_data is None:
                self.logger.warning(f"Malformed update from {platform} ({symbol}): missing bids/asks.")
                return

            book = self.get_or_create_book(platform, symbol)
            if is_snapshot:
                book.apply_snapshot(bids_data, asks_data, last_update_id=update_id)
            else:
                book.apply_delta(bids_data, asks_data, update_id=update_id)
        except Exception as e:
            self.logger.error(f"Error processing update in DataEngine: {e}", exc_info=True)

    def invalidate_platform(self, platform: str) -> None:
        """Invalidate all order books belonging to a disconnected platform."""
        for (plat, _symbol), book in self.order_books.items():
            if plat == platform:
                book.invalidate()

    def get_valid_books_for_symbol(
        self, symbol: str, max_age_seconds: float, now: Optional[float] = None
    ) -> Dict[str, OrderBook]:
        """Return `{platform: OrderBook}` for all synced, fresh, non-crossed books of `symbol`."""
        now_ts = time.monotonic() if now is None else now
        valid: Dict[str, OrderBook] = {}
        for (platform, sym), book in list(self.order_books.items()):
            if sym == symbol and book.is_valid(max_age_seconds=max_age_seconds, now=now_ts):
                valid[platform] = book
        return valid

    async def run(self) -> None:
        self.logger.info("DataEngine running in direct-call mode.")
        while True:
            await asyncio.sleep(3600)
