"""In-process async pub/sub for dashboard updates (optionally mirrored to Redis)."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)


class EventBus:
    def __init__(self, kv=None, max_queue: int = 1000):
        self._subs: set[asyncio.Queue] = set()
        self._kv = kv
        self._max_queue = max_queue
        self.recent: list[dict] = []

    def subscribe(self, max_queue: int | None = None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=max_queue or self._max_queue)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, topic: str, data: Any) -> None:
        msg = {"topic": topic, "ts": datetime.now(UTC).isoformat(), "data": data}
        self.recent.append(msg)
        if len(self.recent) > 200:
            del self.recent[: len(self.recent) - 200]
        for q in list(self._subs):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # slow consumer: drop oldest, keep newest
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    pass
        if self._kv is not None:
            try:
                self._kv.publish("events", json.dumps(msg, default=str))
            except Exception:  # pragma: no cover
                log.debug("redis mirror failed")
