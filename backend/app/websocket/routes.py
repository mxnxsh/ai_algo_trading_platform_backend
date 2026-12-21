"""WebSocket fan-out of engine/agent/market events to the dashboard (read-only channel)."""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

log = logging.getLogger(__name__)
router = APIRouter()


@router.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()
    c = websocket.app.state.container
    q = c.bus.subscribe(c.ws_settings.get("client_queue_size", 1000))
    try:
        await websocket.send_text(json.dumps({"topic": "hello", "data": {"engine": c.engine.status()}}, default=str))
        while True:
            get = asyncio.create_task(q.get())
            recv = asyncio.create_task(websocket.receive_text())
            done, pending = await asyncio.wait({get, recv}, timeout=c.ws_settings.get("heartbeat_seconds", 25),
                                               return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            if not done:
                await websocket.send_text(json.dumps({"topic": "ping"}))
                continue
            if recv in done:
                msg = recv.result()
                if msg == "ping":
                    await websocket.send_text(json.dumps({"topic": "pong"}))
                # the socket is read-only: any other client message is ignored (no commands over WS)
            if get in done:
                await websocket.send_text(json.dumps(get.result(), default=str))
    except WebSocketDisconnect:
        pass
    except Exception:  # pragma: no cover
        log.debug("ws closed", exc_info=True)
    finally:
        c.bus.unsubscribe(q)
