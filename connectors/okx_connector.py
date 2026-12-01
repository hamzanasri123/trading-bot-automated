# connectors/okx_connector.py
"""
Multi-symbol OKX Spot order book connector.
Distinguishes OKX `snapshot` vs `update` frames cleanly, supports multiple symbols
over a single WebSocket connection, and invalidates books on disconnect.
"""
import asyncio
import json
import logging
from typing import Dict, List

import websockets

from engine.data_engine import DataEngine


class OkxConnector:
    LIVE_WS_URL = "wss://ws.okx.com:8443/ws/v5/public"
    PAPER_WS_URL = "wss://wspap.okx.com:8443/ws/v5/public?brokerId=9999"

    def __init__(self, data_engine: DataEngine, symbols: List[str], paper_mode: bool = True) -> None:
        self.name = "OKX"
        self.data_engine = data_engine
        self.symbols = list(symbols)
        self.paper_mode = paper_mode
        self.ws_url = self.PAPER_WS_URL if paper_mode else self.LIVE_WS_URL
        self.mode_log = "(Paper)" if paper_mode else "(Live)"
        self.logger = logging.getLogger(self.__class__.__name__)

        # Map OKX instId ("BTC-USDC") -> unified symbol ("BTC/USDC")
        self._inst_to_unified: Dict[str, str] = {
            sym.replace("/", "-"): sym for sym in self.symbols
        }

    def _build_subscribe_message(self) -> dict:
        args = [{"channel": "books", "instId": inst_id} for inst_id in self._inst_to_unified]
        return {"op": "subscribe", "args": args}

    def _handle_message(self, raw: str) -> None:
        if raw == "pong":
            return
        msg = json.loads(raw)
        if msg.get("event") == "subscribe":
            inst_id = msg.get("arg", {}).get("instId", "unknown")
            self.logger.info(f"[{self.name}] Subscribed to books for {inst_id}.")
            return
        if msg.get("event") == "error":
            self.logger.error(f"[{self.name}] Subscription error: {msg}")
            return

        data_list = msg.get("data")
        if not data_list:
            return

        inst_id = msg.get("arg", {}).get("instId")
        unified_symbol = self._inst_to_unified.get(inst_id)
        if not unified_symbol:
            return

        action = msg.get("action", "update")
        is_snapshot = action == "snapshot"
        payload = data_list[0]
        seq_id = payload.get("seqId")

        self.data_engine.process_update(
            {
                "platform": self.name,
                "symbol": unified_symbol,
                "data": payload,
                "is_snapshot": is_snapshot,
                "update_id": seq_id,
            }
        )

    async def run(self) -> None:
        backoff = 1.0
        subscribe_payload = json.dumps(self._build_subscribe_message())

        while True:
            try:
                self.logger.info(
                    f"[{self.name}] Connecting {self.mode_log} to {self.ws_url} for {self.symbols}..."
                )
                async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=20) as ws:
                    backoff = 1.0
                    await ws.send(subscribe_payload)
                    while True:
                        raw = await ws.recv()
                        self._handle_message(raw)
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
