"""Health, integration status, dashboard summary and engine control."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analytics.metrics import compute_metrics
from app.api.deps import container
from app.core.security import require_admin, require_operator
from app.database.models import PaperTradingSession, Portfolio, Trade
from app.database.session import db_healthy, get_db
from app.paper_trading.engine import EngineError
from app.validation.program import _rows

router = APIRouter(prefix="/api")


@router.get("/health")
def health(c=Depends(container)):
    ok, det = db_healthy()
    s = c.settings
    warnings = []
    if not s.admin_api_token and not s.operator_api_token:
        warnings.append("ADMIN_API_TOKEN not set: mutating endpoints are open (development only)")
    if not s.config_encryption_key:
        warnings.append("CONFIG_ENCRYPTION_KEY not set: credentials use a development key file")
    if c.engine.data_source and c.engine.data_source != "dhan":
        warnings.append(f"engine is using {c.engine.data_source} data, not real market data")
    pend = c.engine.pending_config()
    return {"status": "ok" if ok else "degraded", "database": det, "redis": c.kv.health(),
            "pending_config_changes": len(pend.get("changes", [])),
            "news": c.news.provider_status(), "engine": str(c.engine.state), "execution_mode": "PAPER",
            "paper_trading_enabled": True, "live_trading_enabled": False, "warnings": warnings,
            "interrupted_sessions": c.interrupted_sessions}


@router.get("/system/integrations")
def integrations(c=Depends(container)):
    s = c.settings
    prov = c.engine.provider.status.to_dict() if c.engine.provider else None
    return {
        "market_data": {"configured_mode": s.market_data_mode, "active_source": c.engine.data_source,
                        "dhan_credentials_present": s.dhan_configured, "provider": prov},
        "news": c.news.health(),
        "llm": {"provider": s.llm_provider, "openai_key_present": bool(s.openai_api_key),
                "used_for": "news summaries only; never trading decisions"},
        "redis": c.kv.health(),
        "missing_credentials": [x for x, ok in [("DHAN_CLIENT_ID/DHAN_ACCESS_TOKEN", s.dhan_configured),
                                                ("MARKETAUX_API_TOKEN", bool(s.marketaux_api_token) or "marketaux" not in s.news_providers),
                                                ("OPENAI_API_KEY", bool(s.openai_api_key) or s.llm_provider != "openai"),
                                                ("ADMIN_API_TOKEN", bool(s.admin_api_token))] if not ok],
    }


def _overall(db: Session, session_id: int | None) -> dict:
    q = select(Trade)
    if session_id:
        q = q.where(Trade.session_id == session_id)
    trades = db.scalars(q.order_by(Trade.exit_at)).all()
    m = compute_metrics(_rows(trades), 100_000.0)
    return {k: m[k] for k in ("trades", "win_rate", "win_rate_ci95", "net_pnl", "charges", "profit_factor",
                              "expectancy", "max_drawdown_pct", "sample_note")}


@router.get("/dashboard")
def dashboard(c=Depends(container), db: Session = Depends(get_db)):
    st = c.engine.status()
    sid = c.engine.session_id or db.scalar(select(func.max(PaperTradingSession.id)))
    sess = db.get(PaperTradingSession, sid) if sid else None
    pf = db.scalar(select(Portfolio).where(Portfolio.session_id == sid)) if sid else None
    return {"engine": st, "session": None if sess is None else {
                "id": sess.id, "status": sess.status, "data_source": sess.data_source,
                "validation_eligible": sess.is_validation_eligible, "started_at": sess.started_at.isoformat()},
            "portfolio_db": None if pf is None else {"cash": pf.cash, "realized_pnl": pf.realized_pnl,
                                                     "charges": pf.charges_paid, "max_drawdown_pct": pf.max_drawdown_pct},
            "session_stats": _overall(db, sid) if sid else None,
            "open_positions": c.engine.open_positions_view(),
            "virtual_capital": c.engine.config.risk.virtual_capital}


class StartReq(BaseModel):
    provider: str | None = None   # market data provider name; default = configured primary
    mode: Literal["mock", "csv_replay", "synthetic_replay", "dhan"] | None = None
    resume_session_id: int | None = None
    notes: str | None = None
    confirm: bool = False


class StopReq(BaseModel):
    flatten: bool = True
    confirm: bool = False


class KillReq(BaseModel):
    active: bool
    flatten: bool = True
    confirm: bool = False


def _confirm(flag: bool):
    if not flag:
        raise HTTPException(400, "confirmation required: send confirm=true")


@router.get("/engine/status")
def engine_status(c=Depends(container)):
    return c.engine.status()


@router.post("/engine/start")
async def engine_start(body: StartReq, c=Depends(container), actor=Depends(require_operator)):
    _confirm(body.confirm)
    try:
        return await c.engine.start(body.mode, resume_session_id=body.resume_session_id, notes=body.notes,
                                    provider=body.provider)
    except EngineError as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}") from e


@router.post("/engine/stop")
async def engine_stop(body: StopReq, c=Depends(container), actor=Depends(require_operator)):
    _confirm(body.confirm)
    return await c.engine.stop(flatten=body.flatten)


@router.post("/engine/pause")
def engine_pause(c=Depends(container), actor=Depends(require_operator)):
    try:
        return c.engine.pause()
    except EngineError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/engine/resume")
def engine_resume(c=Depends(container), actor=Depends(require_operator)):
    try:
        return c.engine.resume()
    except EngineError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/engine/kill-switch")
def engine_kill(body: KillReq, c=Depends(container), actor=Depends(require_operator)):
    _confirm(body.confirm)
    try:
        return c.engine.kill_switch(body.active, body.flatten)
    except EngineError as e:
        raise HTTPException(409, str(e)) from e


class ApplyReq(BaseModel):
    confirm: bool = False


@router.post("/engine/apply-config")
def engine_apply_config(body: ApplyReq, c=Depends(container), actor=Depends(require_admin)):
    """Explicit safe transition of a PAUSED session to the current configuration."""
    _confirm(body.confirm)
    try:
        return c.engine.apply_pending_config(actor)
    except EngineError as e:
        raise HTTPException(409, str(e)) from e


@router.get("/engine/sessions")
def sessions(db: Session = Depends(get_db)):
    rows = db.scalars(select(PaperTradingSession).order_by(PaperTradingSession.id.desc()).limit(50)).all()
    return [{"id": r.id, "status": r.status, "data_source": r.data_source, "started_at": r.started_at.isoformat(),
             "stopped_at": r.stopped_at.isoformat() if r.stopped_at else None, "validation_eligible": r.is_validation_eligible,
             "strategy": f"{r.strategy_code} v{r.strategy_version}", "config_version": r.trading_config_version,
             "kill_switch": r.kill_switch} for r in rows]
