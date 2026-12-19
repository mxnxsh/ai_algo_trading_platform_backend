"""FastAPI entry point. Paper trading only."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import routes_research, routes_system, routes_trading
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.database.session import init_db, session_factory
from app.paper_trading.engine import mark_interrupted_sessions
from app.services.container import build_container
from app.websocket import routes as ws_routes

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    init_db(settings.database_url)
    c = build_container(settings)
    c.interrupted_sessions = mark_interrupted_sessions(session_factory())
    app.state.container = c
    if settings.app_env != "test":
        c.news.start()
    if settings.engine_autostart and c.interrupted_sessions:
        try:
            await c.engine.start(resume_session_id=c.interrupted_sessions[-1])
        except Exception:
            log.exception("auto-resume failed")
    log.info("startup complete: execution_mode=PAPER live_trading_enabled=False")
    yield
    await c.news.stop()
    if str(c.engine.state) != "STOPPED":
        await c.engine.stop(flatten=False, reason="shutdown")
    for t in c.backtest_tasks.values():
        t.cancel()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="AI Algo Trading Research Platform (PAPER ONLY)", version="0.1.0", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT"], allow_headers=["Content-Type", "X-Admin-Token"])
    app.include_router(routes_system.router)
    app.include_router(routes_trading.router)
    app.include_router(routes_research.router)
    app.include_router(ws_routes.router)
    return app


app = create_app()
