"""Agents, scanner, news, positions, trades, orders, risk."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import container
from app.core.clock import IST, as_db, from_db, to_ist
from app.core.security import require_operator
from app.database.models import (
    AgentDecision,
    AgentRun,
    NewsArticle,
    NewsSentiment,
    Order,
    Position,
    RiskEvent,
    Stock,
    Trade,
)
from app.database.session import get_db

router = APIRouter(prefix="/api")
AGENTS = [("market", "Market Analysis Agent"), ("technical", "Technical Analysis Agent"),
          ("news", "News Intelligence Agent"), ("volatility", "Volatility & Liquidity Agent"),
          ("risk", "Risk Management Agent"), ("decision", "Final Trade Decision Agent"),
          ("monitoring", "Trade Monitoring Agent")]


def _iso(dt):
    return from_db(dt).isoformat() if dt else None


def _summary(name: str, out: dict | None) -> str:
    if not out:
        return ""
    if name == "decision":
        return out.get("reasoning_summary", "")
    if name == "market":
        return f"{out.get('market_trend')} / {out.get('market_regime')} (source {out.get('index_source')})"
    if name == "technical":
        return f"signal {out.get('signal')}; entry {out.get('entry_price')} SL {out.get('stop_loss')} TGT {out.get('target_price')}"
    if name == "news":
        return f"{out.get('provider_status')} risk {out.get('trading_risk')} -> {out.get('recommendation')} ({out.get('headline_count')} items)"
    if name == "volatility":
        return f"{out.get('volatility_level')} vol, spread {out.get('spread_percentage')}% ({out.get('spread_source')}), liquidity {out.get('liquidity_score')}"
    if name == "risk":
        return f"{'approved' if out.get('approved') else 'rejected'} qty {out.get('position_size')} risk Rs {out.get('risk_amount')} net R:R {out.get('reward_risk_ratio')}"
    return ""


@router.get("/agents/overview")
def agents_overview(db: Session = Depends(get_db), c=Depends(container)):
    since = as_db(datetime.now(IST) - timedelta(days=1))
    out = []
    for name, label in AGENTS:
        last = db.scalar(select(AgentDecision).where(AgentDecision.agent_name == name)
                         .order_by(AgentDecision.id.desc()).limit(1))
        counts = dict(db.execute(select(AgentDecision.status, func.count()).where(AgentDecision.agent_name == name,
                                                                                  AgentDecision.started_at >= since)
                                 .group_by(AgentDecision.status)).all())
        item = {"agent": name, "name": label, "runs_24h": sum(counts.values()), "status_24h": counts,
                "current_status": "IDLE" if last is None else last.status}
        if name == "monitoring":
            mon = [m for m in c.bus.recent if m["topic"] == "monitoring"][-1:] if c.bus.recent else []
            item.update(current_status="ACTIVE" if c.engine.broker and c.engine.broker.open_positions() else "IDLE",
                        latest=mon[0]["data"] if mon else None, last_execution=mon[0]["ts"] if mon else None,
                        reasoning_summary=mon[0]["data"].get("reason") if mon else "", deterministic=True)
        elif last is not None:
            item.update(last_execution=_iso(last.finished_at), run_id=last.run_id, confidence=last.confidence,
                        recommendation=last.recommendation, error=last.error, duration_ms=last.duration_ms,
                        rejection_reasons=(last.output or {}).get("rejection_reasons"),
                        reasoning_summary=_summary(name, last.output), latest=last.output)
        out.append(item)
    return out


@router.get("/agents/runs")
def agent_runs(limit: int = Query(50, le=500), symbol: str | None = None, decision: str | None = None,
               db: Session = Depends(get_db)):
    q = select(AgentRun).order_by(AgentRun.started_at.desc()).limit(limit)
    if symbol:
        q = q.where(AgentRun.symbol == symbol.upper())
    if decision:
        q = q.where(AgentRun.decision == decision.upper())
    return [{"id": r.id, "signal_key": r.signal_key, "attempt": r.attempt, "symbol": r.symbol, "status": r.status,
             "decision": r.decision, "bar_ts": _iso(r.bar_ts), "started_at": _iso(r.started_at), "duration_ms": r.duration_ms,
             "mode": r.mode, "data_source": r.data_source, "failed_checks": (r.summary or {}).get("failed_checks"),
             "reasoning": (r.summary or {}).get("reasoning")} for r in db.scalars(q).all()]


@router.get("/agents/runs/{run_id}")
def agent_run_detail(run_id: str, db: Session = Depends(get_db)):
    r = db.get(AgentRun, run_id)
    if r is None:
        raise HTTPException(404, "run not found")
    decs = db.scalars(select(AgentDecision).where(AgentDecision.run_id == run_id).order_by(AgentDecision.id)).all()
    return {"run": {"id": r.id, "signal_key": r.signal_key, "symbol": r.symbol, "status": r.status, "decision": r.decision,
                    "bar_ts": _iso(r.bar_ts), "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at),
                    "duration_ms": r.duration_ms, "summary": r.summary, "data_source": r.data_source},
            "workflow": [{"agent": d.agent_name, "status": d.status, "recommendation": d.recommendation,
                          "confidence": d.confidence, "duration_ms": d.duration_ms, "attempts": d.attempts,
                          "error": d.error, "summary": _summary(d.agent_name, d.output), "output": d.output} for d in decs]}


@router.get("/scanner")
def scanner(c=Depends(container)):
    rows = sorted(c.engine.scanner.values(), key=lambda r: r["symbol"])
    return {"data_source": c.engine.data_source, "engine": str(c.engine.state), "rows": rows}


@router.get("/news")
def news(symbol: str | None = None, limit: int = Query(50, le=200), include_mock: bool = True,
         db: Session = Depends(get_db)):
    q = select(NewsArticle).order_by(NewsArticle.published_at.desc()).limit(limit)
    if not include_mock:
        q = q.where(NewsArticle.is_mock.is_(False))
    if symbol:
        sid = db.scalar(select(Stock.id).where(Stock.symbol == symbol.upper()))
        q = q.join(NewsSentiment, NewsSentiment.article_id == NewsArticle.id).where(NewsSentiment.stock_id == sid)
    arts = db.scalars(q).all()
    out = []
    for a in arts:
        sents = a.sentiments
        top = max(sents, key=lambda x: x.impact_score) if sents else None
        out.append({"id": a.id, "headline": a.headline, "provider": a.provider, "source": a.source_name, "url": a.url,
                    "published_at": _iso(a.published_at), "ingested_at": _iso(a.ingested_at), "symbols": a.symbols,
                    "category": a.event_category, "is_mock": a.is_mock,
                    "sentiment": top.sentiment if top else None, "confidence": top.confidence if top else None,
                    "sentiment_model": top.model if top else None, "impact": top.impact_score if top else None,
                    "summary": top.summary if top else None})
    return out


@router.get("/news/health")
def news_health(c=Depends(container)):
    return c.news.health()


@router.post("/news/poll")
async def news_poll(c=Depends(container), actor=Depends(require_operator)):
    n = await c.news.poll_once()
    return {"ingested": n, "health": c.news.health()}


@router.get("/positions/open")
def open_positions(c=Depends(container)):
    return c.engine.open_positions_view()


def _trade_query(db, symbol, side, exit_reason, session_id, start, end):
    q = select(Trade).order_by(Trade.exit_at.desc())
    if symbol:
        q = q.where(Trade.symbol == symbol.upper())
    if side:
        q = q.where(Trade.side == side.upper())
    if exit_reason:
        q = q.where(Trade.exit_reason == exit_reason.upper())
    if session_id:
        q = q.where(Trade.session_id == session_id)
    if start:
        q = q.where(Trade.exit_at >= as_db(datetime.combine(start, datetime.min.time(), IST)))
    if end:
        q = q.where(Trade.exit_at < as_db(datetime.combine(end + timedelta(days=1), datetime.min.time(), IST)))
    return q


def _trade_dict(t: Trade) -> dict:
    return {"id": t.id, "session_id": t.session_id, "symbol": t.symbol, "side": t.side, "quantity": t.quantity,
            "entry_price": t.entry_price, "exit_price": t.exit_price, "entry_at": _iso(t.entry_at), "exit_at": _iso(t.exit_at),
            "entry_at_ist": to_ist(from_db(t.entry_at)).strftime("%Y-%m-%d %H:%M:%S"),
            "gross_pnl": t.gross_pnl, "charges": t.charges, "net_pnl": t.net_pnl, "r_multiple": t.r_multiple,
            "planned_rr": t.planned_rr, "exit_reason": t.exit_reason, "holding_minutes": round(t.holding_seconds / 60, 1),
            "strategy": f"{t.strategy_code} v{t.strategy_version}", "market_regime": t.market_regime,
            "config_snapshot": t.config_snapshot_version,
            "data_source": t.data_source, "decision_run_id": t.decision_run_id}


@router.get("/trades")
def trades(symbol: str | None = None, side: str | None = None, exit_reason: str | None = None,
           session_id: int | None = None, start: date | None = None, end: date | None = None,
           limit: int = Query(200, le=5000), db: Session = Depends(get_db)):
    return [_trade_dict(t) for t in db.scalars(_trade_query(db, symbol, side, exit_reason, session_id, start, end).limit(limit))]


@router.get("/trades/export.csv")
def trades_csv(symbol: str | None = None, side: str | None = None, exit_reason: str | None = None,
               session_id: int | None = None, start: date | None = None, end: date | None = None,
               db: Session = Depends(get_db)):
    rows = [_trade_dict(t) for t in db.scalars(_trade_query(db, symbol, side, exit_reason, session_id, start, end))]
    buf = io.StringIO()
    cols = list(rows[0].keys()) if rows else ["id"]
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=trades.csv"})


@router.get("/trades/{trade_id}")
def trade_detail(trade_id: int, db: Session = Depends(get_db)):
    t = db.get(Trade, trade_id)
    if t is None:
        raise HTTPException(404, "trade not found")
    out = _trade_dict(t)
    out["explanation"] = t.explanation
    if t.decision_run_id:
        out["workflow"] = agent_run_detail(t.decision_run_id, db)["workflow"] if db.get(AgentRun, t.decision_run_id) else None
    pos = db.get(Position, t.position_id)
    if pos:
        orders = db.scalars(select(Order).where(Order.position_id == pos.id).order_by(Order.id)).all()
        out["orders"] = [{"client_order_id": o.client_order_id, "purpose": o.purpose, "side": o.side, "type": o.order_type,
                          "qty": o.quantity, "filled": o.filled_quantity, "avg": o.avg_fill_price, "status": o.status,
                          "trigger": o.trigger_price, "limit": o.limit_price} for o in orders]
    return out


@router.get("/orders")
def orders(limit: int = Query(100, le=1000), status: str | None = None, db: Session = Depends(get_db)):
    q = select(Order).order_by(Order.id.desc()).limit(limit)
    if status:
        q = q.where(Order.status == status.upper())
    return [{"id": o.id, "client_order_id": o.client_order_id, "symbol": o.symbol, "side": o.side, "type": o.order_type,
             "purpose": o.purpose, "quantity": o.quantity, "filled": o.filled_quantity, "avg_fill_price": o.avg_fill_price,
             "limit": o.limit_price, "trigger": o.trigger_price, "status": o.status, "reject_reason": o.reject_reason,
             "submitted_at": _iso(o.submitted_at), "is_paper": o.is_paper} for o in db.scalars(q)]


@router.get("/risk")
def risk(c=Depends(container), db: Session = Depends(get_db)):
    cfg = c.engine.config
    st = c.engine.status()
    today = st.get("today") or {}
    cap = cfg.risk.virtual_capital
    daily_limit = cap * cfg.risk.daily_loss_limit_pct / 100
    loss_used = max(0.0, -(today.get("realized_net") or 0.0))
    events = db.scalars(select(RiskEvent).order_by(RiskEvent.id.desc()).limit(100)).all()
    return {
        "limits": cfg.risk.model_dump(), "session": cfg.session.model_dump(mode="json"),
        "agent_policy": cfg.agents.model_dump(), "execution_model": cfg.execution.model_dump(),
        "usage": {
            "open_positions": (st.get("portfolio") or {}).get("open_positions", 0), "max_open_positions": cfg.risk.max_open_positions,
            "trades_today": today.get("entries", 0), "max_trades_per_day": cfg.risk.max_trades_per_day,
            "daily_loss_used": round(loss_used, 2), "daily_loss_limit": round(daily_limit, 2),
            "daily_loss_used_pct": round(loss_used / daily_limit * 100, 1) if daily_limit else 0,
            "consecutive_losses": today.get("consecutive_losses", 0),
            "max_consecutive_losses": cfg.risk.max_consecutive_losses,
            "risk_per_trade_amount": round(cap * cfg.risk.risk_per_trade_pct / 100, 2),
        },
        "kill_switch": st["kill_switch"], "engine_state": st["state"], "execution_mode": "PAPER",
        "events": [{"id": e.id, "ts": _iso(e.ts), "type": e.event_type, "severity": e.severity, "symbol": e.symbol,
                    "detail": e.detail} for e in events],
    }


@router.get("/agents/management")
def agents_management(db: Session = Depends(get_db), c=Depends(container)):
    """Configuration + runtime statistics for every agent (AI Agent Management page)."""
    from app.database.models import AIUsageLog

    since = as_db(datetime.now(IST) - timedelta(days=1))
    cfgs = {a["name"]: a for a in c.config.list("agent")}
    out = []
    for name, label in AGENTS:
        last = db.scalar(select(AgentDecision).where(AgentDecision.agent_name == name).order_by(AgentDecision.id.desc()).limit(1))
        stats = db.execute(select(func.count(AgentDecision.id), func.avg(AgentDecision.duration_ms),
                                  func.max(AgentDecision.duration_ms))
                           .where(AgentDecision.agent_name == name, AgentDecision.started_at >= since)).one()
        errs = db.scalars(select(AgentDecision).where(AgentDecision.agent_name == name,
                                                      AgentDecision.status.in_(["FAILED", "TIMEOUT"]))
                          .order_by(AgentDecision.id.desc()).limit(5)).all()
        tok = db.execute(select(func.coalesce(func.sum(AIUsageLog.prompt_tokens), 0),
                                func.coalesce(func.sum(AIUsageLog.completion_tokens), 0), func.count(AIUsageLog.id))
                         .where(AIUsageLog.agent == name, AIUsageLog.ts >= since)).one()
        engine_cfg = (c.engine.resolved.agents.get(name) if c.engine.resolved else None)
        out.append({**cfgs.get(name, {"name": name}), "label": label,
                    "status": "DISABLED" if not cfgs.get(name, {}).get("value", {}).get("enabled", True)
                    else (last.status if last else "IDLE"),
                    "last_execution": _iso(last.finished_at) if last else None,
                    "last_duration_ms": last.duration_ms if last else None,
                    "runs_24h": int(stats[0] or 0), "avg_duration_ms_24h": round(float(stats[1]), 1) if stats[1] else None,
                    "max_duration_ms_24h": stats[2],
                    "recent_errors": [{"ts": _iso(e.started_at), "status": e.status, "error": e.error} for e in errs],
                    "tokens_24h": {"prompt": int(tok[0]), "completion": int(tok[1]), "calls": int(tok[2])},
                    "running_session_settings": engine_cfg})
    return out


@router.get("/agents/{name}/history")
def agent_history(name: str, limit: int = Query(50, le=500), db: Session = Depends(get_db)):
    rows = db.scalars(select(AgentDecision).where(AgentDecision.agent_name == name)
                      .order_by(AgentDecision.id.desc()).limit(limit)).all()
    runs = {r.id: r for r in db.scalars(select(AgentRun).where(AgentRun.id.in_([x.run_id for x in rows])))}
    return [{"run_id": d.run_id, "symbol": runs[d.run_id].symbol if d.run_id in runs else None,
             "final_decision": runs[d.run_id].decision if d.run_id in runs else None,
             "config_snapshot": runs[d.run_id].config_snapshot_version if d.run_id in runs else None,
             "status": d.status, "recommendation": d.recommendation, "confidence": d.confidence,
             "duration_ms": d.duration_ms, "attempts": d.attempts, "error": d.error, "ts": _iso(d.started_at),
             "summary": _summary(name, d.output)} for d in rows]
