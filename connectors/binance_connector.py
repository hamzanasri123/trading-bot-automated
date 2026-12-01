# connectors/binance_connector.py
"""
Multi-symbol Binance Spot order book connector.
Uses REST depth snapshot + combined WebSocket depth stream (@depth@100ms)
with sequence validation and exponential backoff on reconnect.
"""
import asyncio
import json
import logging
from typing import Dict, List

import httpx
import websockets

from engine.data_engine import DataEngine


class BinanceConnector:
    REST_DEPTH_URL = "https://api.binance.com/api/v3/depth"
    WS_STREAM_BASE = "wss://stream.binance.com:9443/stream?streams="

    def __init__(self, data_engine: DataEngine, symbols: List[str], paper_mode: bool = True) -> None:
        self.name = "Binance"
        self.data_engine = data_engine
        self.symbols = list(symbols)
        self.paper_mode = paper_mode
        self.logger = logging.getLogger(self.__class__.__name__)

        # Map stream symbol ("btcusdc") -> unified symbol ("BTC/USDC")
        self._ws_to_unified: Dict[str, str] = {
            sym.replace("/", "").lower(): sym for sym in self.symbols
        }
        streams = "/".join(f"{ws_sym}@depth@100ms" for ws_sym in self._ws_to_unified)
        self.ws_url = f"{self.WS_STREAM_BASE}{streams}"

    async def _fetch_snapshot(self, client: httpx.AsyncClient, unified_symbol: str) -> bool:
        api_symbol = unified_symbol.replace("/", "").upper()
        try:
            resp = await client.get(
                self.REST_DEPTH_URL,
                params={"symbol": api_symbol, "limit": 100},
                timeout=10.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            self.data_engine.process_snapshot(
                platform=self.name,
                symbol=unified_symbol,
                bids=payload.get("bids", []),
                asks=payload.get("asks", []),
                last_update_id=payload.get("lastUpdateId"),
            )
            self.logger.info(
                f"[{self.name}] Snapshot synced for {unified_symbol} (lastUpdateId={payload.get('lastUpdateId')})."
            )
            return True
        except Exception as e:
            self.logger.error(f"[{self.name}] Failed to fetch snapshot for {unified_symbol}: {e}")
            return False

    async def _sync_all_snapshots(self, client: httpx.AsyncClient) -> None:
        await asyncio.gather(*(self._fetch_snapshot(client, sym) for sym in self.symbols))

    def _handle_depth_message(self, payload: dict) -> bool:
        """
        Process a single depth delta from Binance combined stream.
        Returns False if a sequence gap is detected and a resync is needed.
        """
        stream_name = payload.get("stream", "")
        data = payload.get("data", payload)
        ws_sym = stream_name.split("@")[0].lower() if "@" in stream_name else str(data.get("s", "")).lower()
        unified_symbol = self._ws_to_unified.get(ws_sym)
        if not unified_symbol:
            return True

        book = self.data_engine.order_books.get((self.name, unified_symbol))
        if book is None or not book.is_synced or book.last_update_id is None:
            return True

        first_u = data.get("U")
        final_u = data.get("u")
        if final_u is None or first_u is None:
            return True

        # Drop stale events older than or equal to our snapshot
        if final_u <= book.last_update_id:
            return True

        # Detect sequence gap (strictly after initial bridge)
        if first_u > book.last_update_id + 1:
            self.logger.warning(
                f"[{self.name}] Sequence gap on {unified_symbol} "
                f"(expected <= {book.last_update_id + 1}, got U={first_u}). Resyncing..."
            )
            book.invalidate()
            return False

        self.data_engine.process_update(
            {
                "platform": self.name,
                "symbol": unified_symbol,
                "data": data,
                "is_snapshot": False,
                "update_id": final_u,
            }
        )
        return True

    async def run(self) -> None:
        backoff = 1.0
        async with httpx.AsyncClient() as http_client:
            while True:
                try:
                    self.logger.info(f"[{self.name}] Connecting to combined stream for {self.symbols}...")
                    async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=20) as ws:
                        backoff = 1.0
                        await self._sync_all_snapshots(http_client)
                        self.logger.info(f"[{self.name}] Streaming order books for {self.symbols}.")

                        while True:
                            raw = await ws.recv()
                            msg = json.loads(raw)
                            ok = self._handle_depth_message(msg)
                            if not ok:
                                # Resync only affected/invalidated symbols
                                for sym in self.symbols:
                                    b = self.data_engine.order_books.get((self.name, sym))
                                    if b is None or not b.is_synced:
                                        await self._fetch_snapshot(http_client, sym)
                except asyncio.CancelledError:
                    self.data_engine.invalidate_platform(self.name)
                    raise
                except Exception as e:
                    self.data_engine.invalidate_platform(self.name)
                    self.logger.error(
                        f"[{self.name}] Stream error ({type(e).__name__}: {e}). Reconnecting in {backoff:.1f}s..."
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 30.0)
