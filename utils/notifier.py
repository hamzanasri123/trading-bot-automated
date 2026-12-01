# utils/notifier.py
"""
Asynchronous Telegram notification worker with rate-limiting and reusable HTTP client.
"""
import asyncio
import logging
from typing import Optional

import httpx


class Notifier:
    def __init__(self, token: str, chat_id: str) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        if not token or not chat_id or "YOUR" in token:
            self.logger.info("Telegram credentials not configured; notifications disabled.")
            self.enabled = False
            self.token = ""
            self.chat_id = ""
            self.base_url = ""
            self.message_queue: asyncio.Queue = asyncio.Queue()
            self.worker_task: Optional[asyncio.Task] = None
            return

        self.token = token
        self.chat_id = chat_id
        self.base_url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        self.enabled = True
        self.message_queue = asyncio.Queue(maxsize=100)
        self.worker_task = None

    async def start_worker(self) -> None:
        if self.enabled and self.worker_task is None:
            self.worker_task = asyncio.create_task(self._message_worker())
            self.logger.info("Telegram notification worker started.")

    async def stop_worker(self) -> None:
        if self.worker_task is not None:
            self.worker_task.cancel()
            try:
                await self.worker_task
            except asyncio.CancelledError:
                pass
            self.worker_task = None
            self.logger.info("Telegram notification worker stopped.")

    async def _message_worker(self) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            while True:
                message = await self.message_queue.get()
                try:
                    data = {"chat_id": self.chat_id, "text": message, "parse_mode": "Markdown"}
                    response = await client.post(self.base_url, data=data)
                    if response.status_code != 200:
                        self.logger.error(
                            f"Telegram send failed (HTTP {response.status_code}): {response.text}"
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger.error(f"Telegram worker exception: {e}")
                finally:
                    self.message_queue.task_done()
                await asyncio.sleep(1.0)

    async def send_message(self, message: str) -> None:
        if not self.enabled:
            return
        try:
            self.message_queue.put_nowait(message)
        except asyncio.QueueFull:
            self.logger.warning("Telegram queue full; dropping notification.")
