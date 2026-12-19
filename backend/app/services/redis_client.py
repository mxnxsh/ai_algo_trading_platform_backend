"""Optional Redis. Trading never depends on it; failures degrade to in-process state."""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger(__name__)


class KeyValueStore:
    """SETNX-style dedupe and small key/value cache with Redis or in-memory backend."""

    def __init__(self, redis_url: str | None = None, client: Any = None):
        self._mem: dict[str, tuple[str, float | None]] = {}
        self._client = client
        self.backend = "memory"
        self.last_error: str | None = None
        if client is None and redis_url:
            try:
                import redis

                self._client = redis.Redis.from_url(redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
                                                    decode_responses=True)
                self._client.ping()
            except Exception as e:  # pragma: no cover - depends on environment
                log.warning("redis unavailable, using in-memory store: %s", type(e).__name__)
                self.last_error = type(e).__name__
                self._client = None
        if self._client is not None:
            self.backend = "redis"

    # -- internal fallbacks
    def _mem_get(self, key: str) -> str | None:
        v = self._mem.get(key)
        if v is None:
            return None
        val, exp = v
        if exp is not None and exp < time.time():
            self._mem.pop(key, None)
            return None
        return val

    def _degrade(self, e: Exception) -> None:
        self.last_error = type(e).__name__
        log.warning("redis operation failed, degrading to memory: %s", self.last_error)
        self._client = None
        self.backend = "memory(degraded)"

    def set_if_absent(self, key: str, value: str, ttl_seconds: int | None = None) -> bool:
        if self._client is not None:
            try:
                return bool(self._client.set(key, value, nx=True, ex=ttl_seconds))
            except Exception as e:
                self._degrade(e)
        if self._mem_get(key) is not None:
            return False
        self._mem[key] = (value, time.time() + ttl_seconds if ttl_seconds else None)
        return True

    def set(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        if self._client is not None:
            try:
                self._client.set(key, value, ex=ttl_seconds)
                return
            except Exception as e:
                self._degrade(e)
        self._mem[key] = (value, time.time() + ttl_seconds if ttl_seconds else None)

    def get(self, key: str) -> str | None:
        if self._client is not None:
            try:
                return self._client.get(key)
            except Exception as e:
                self._degrade(e)
        return self._mem_get(key)

    def publish(self, channel: str, message: str) -> None:
        if self._client is not None:
            try:
                self._client.publish(channel, message)
            except Exception as e:
                self._degrade(e)

    def health(self) -> dict:
        ok = self.backend == "redis"
        if ok:
            try:
                self._client.ping()
            except Exception as e:
                self._degrade(e)
                ok = False
        return {"backend": self.backend, "ok": ok, "last_error": self.last_error}
