"""Webhook notifications for risk events (Slack/Teams/Discord-compatible JSON `text` payload).

Configuration: system_configs/notifications (enabled, min_severity); the webhook URL is an encrypted
credential. Delivery is fire-and-forget and can never block or affect trading.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx

log = logging.getLogger(__name__)
SEVERITY = {"INFO": 0, "WARN": 1, "CRITICAL": 2}


class Notifier:
    def __init__(self, config_service, transport: httpx.AsyncBaseTransport | None = None):
        self.cs = config_service
        self.transport = transport
        self.sent = 0
        self.failed = 0
        self.last_error: str | None = None

    def _settings(self) -> tuple[dict, str | None]:
        try:
            v = self.cs.get_value("system", "notifications")
            url = self.cs.credentials("system", "notifications").get("webhook_url")
            return v, url
        except Exception:
            return {"enabled": False}, None

    async def send(self, text: str, severity: str = "CRITICAL", force: bool = False) -> dict:
        v, url = self._settings()
        if not force and (not v.get("enabled") or SEVERITY.get(severity, 0) < SEVERITY.get(v.get("min_severity", "CRITICAL"), 2)):
            return {"sent": False, "reason": "disabled or below min_severity"}
        if not url:
            return {"sent": False, "reason": "webhook URL not configured"}
        try:
            async with httpx.AsyncClient(timeout=10, transport=self.transport) as c:
                r = await c.post(url, json={"text": f"[{severity}] {text}",
                                            "ts": datetime.now(UTC).isoformat(), "source": "ai-algo-trading (PAPER)"})
                r.raise_for_status()
            self.sent += 1
            return {"sent": True, "status": r.status_code}
        except Exception as e:
            self.failed += 1
            self.last_error = f"{type(e).__name__}: {e}"[:300]
            log.warning("notification failed: %s", self.last_error)
            return {"sent": False, "reason": self.last_error}

    def notify(self, text: str, severity: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self.send(text, severity))
