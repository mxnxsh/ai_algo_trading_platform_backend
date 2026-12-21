"""AI model operations (test, default, usage) and provider operations (test, instrument sync)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.api.deps import container
from app.api.routes_config import _raise
from app.configuration.service import ConfigError, Principal
from app.core.security import require_admin, require_operator
from app.database.models import AIModel, AIUsageLog, Stock
from app.database.session import get_db

router = APIRouter(prefix="/api")


@router.post("/ai/models/{name}/test")
async def test_model(name: str, c=Depends(container), p: Principal = Depends(require_operator)):
    res = await c.llm.test_model(name)
    c.config.record_status("ai_model", name, res.ok, res.latency_ms, res.error)
    c.config.audit_action(p, "MODEL_TEST", "ai_model", name, "OK" if res.ok else "FAILED",
                          detail={"latency_ms": res.latency_ms, "error": res.error})
    return {"ok": res.ok, "latency_ms": res.latency_ms, "prompt_tokens": res.prompt_tokens,
            "completion_tokens": res.completion_tokens, "error": res.error, "response": res.data}


@router.post("/ai/models/{name}/default")
def set_default(name: str, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.set_default_model(name, p)
    except ConfigError as e:
        _raise(e)


@router.get("/ai/usage")
def usage(model: str | None = None, agent: str | None = None, limit: int = Query(200, le=2000),
          db: Session = Depends(get_db)):
    q = select(AIUsageLog).order_by(AIUsageLog.id.desc()).limit(limit)
    if model:
        q = q.where(AIUsageLog.model_name == model)
    if agent:
        q = q.where(AIUsageLog.agent == agent)
    return [{"ts": u.ts.replace(tzinfo=UTC).isoformat(), "model": u.model_name, "agent": u.agent, "purpose": u.purpose,
             "success": u.success, "latency_ms": u.latency_ms, "prompt_tokens": u.prompt_tokens,
             "completion_tokens": u.completion_tokens, "attempt": u.attempt, "fallback_from": u.fallback_from,
             "error": u.error} for u in db.scalars(q)]


@router.get("/ai/stats")
def stats(days: int = 7, db: Session = Depends(get_db)):
    since = (datetime.now(UTC) - timedelta(days=days)).replace(tzinfo=None)

    def agg(col):
        rows = db.execute(select(col, func.count(AIUsageLog.id), func.sum(func.coalesce(AIUsageLog.prompt_tokens, 0)),
                                 func.sum(func.coalesce(AIUsageLog.completion_tokens, 0)), func.avg(AIUsageLog.latency_ms),
                                 func.sum(case((AIUsageLog.success.is_(False), 1), else_=0)))
                          .where(AIUsageLog.ts >= since).group_by(col)).all()
        return {str(r[0]): {"calls": r[1], "prompt_tokens": int(r[2] or 0), "completion_tokens": int(r[3] or 0),
                            "avg_latency_ms": round(float(r[4]), 1) if r[4] is not None else None,
                            "errors": int(r[5] or 0)} for r in rows}

    return {"days": days, "by_model": agg(AIUsageLog.model_name), "by_agent": agg(AIUsageLog.agent)}


@router.post("/providers/{domain}/{name}/test")
async def test_provider(domain: str, name: str, c=Depends(container), p: Principal = Depends(require_operator)):
    from app.services.container import build_news_providers
    from app.services.provider_tests import test_market_data, test_news

    try:
        ent = c.config.get(domain, name)
    except ConfigError as e:
        _raise(e)
    if domain == "market_data_provider":
        res = await test_market_data(ent["provider_type"], ent["value"], c.config.credentials(domain, name))
    elif domain == "news_provider":
        provs, _ = build_news_providers(c.config, c.validation.sf)
        prov = next((x for x in provs if x.name == name), None)
        if prov is None:
            res = {"ok": False, "detail": "provider is disabled or missing credentials"}
        else:
            res = await test_news(prov)
    else:
        raise HTTPException(422, "domain must be market_data_provider or news_provider")
    c.config.record_status(domain, name, res["ok"], res.get("latency_ms"), None if res["ok"] else res.get("detail"))
    c.config.audit_action(p, "PROVIDER_TEST", domain, name, "OK" if res["ok"] else "FAILED",
                          detail={k: v for k, v in res.items() if k != "sample"})
    return res


@router.post("/providers/market_data_provider/{name}/sync-instruments")
async def sync_instruments(name: str, c=Depends(container), p: Principal = Depends(require_admin),
                           db: Session = Depends(get_db)):
    """Map every stock in the stocks master to its Dhan security id from Dhan's public instrument master."""
    from app.market_data.dhan import SCRIP_MASTER_URL, load_scrip_master_nse_equity

    ent = c.config.get("market_data_provider", name)
    if ent["provider_type"] != "dhan":
        raise HTTPException(422, "instrument sync applies to Dhan providers")
    try:
        async with httpx.AsyncClient(timeout=90) as cl:
            r = await cl.get(SCRIP_MASTER_URL)
            r.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"could not download Dhan instrument master: {type(e).__name__}") from e
    stocks = db.scalars(select(Stock)).all()
    mapping = load_scrip_master_nse_equity(r.text, [x.symbol for x in stocks])
    for st in stocks:
        if st.symbol in mapping:
            st.dhan_security_id, st.dhan_segment = mapping[st.symbol]
    db.commit()
    missing = sorted(x.symbol for x in stocks if x.symbol not in mapping)
    c.config.audit_action(p, "INSTRUMENT_SYNC", "market_data_provider", name, "APPLIED",
                          detail={"mapped": len(mapping), "unmapped": missing[:100]})
    return {"mapped": len(mapping), "unmapped": missing}


@router.get("/ai/models/summary")
def model_summary(db: Session = Depends(get_db)):
    out = {}
    for m in db.scalars(select(AIModel)).all():
        last = db.scalar(select(AIUsageLog).where(AIUsageLog.model_id == m.id, AIUsageLog.success.is_(False))
                         .order_by(AIUsageLog.id.desc()).limit(1))
        out[m.name] = {"last_error": last.error if last else None,
                       "last_error_at": last.ts.replace(tzinfo=UTC).isoformat() if last else None}
    return out
