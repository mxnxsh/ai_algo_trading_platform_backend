"""Configuration management API: generic CRUD/versioning/rollback/audit for every domain, plus
trading-mode, strategy, universe and system operations. Every write is validated, versioned and audited
by ConfigService; reads never include secrets."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.api.deps import container
from app.configuration.hard_limits import HARD_LIMITS, LIVE_ORDER_PATH_AVAILABLE, MANDATORY_AGENTS
from app.configuration.service import ConfigError, Principal
from app.core.security import require_admin, require_operator
from app.database.models import PaperTradingSession, Portfolio, Stock, Trade
from app.database.session import db_healthy, get_db
from app.strategies.registry import type_catalogue

router = APIRouter(prefix="/api")


def _raise(e: ConfigError):
    raise HTTPException(e.status, e.to_dict()) from e


# ------------------------------------------------------------------ generic
class UpdateBody(BaseModel):
    value: dict
    change_note: str = Field(..., min_length=3, max_length=500)
    confirm: bool = False
    expected_version: int | None = None


class CreateBody(BaseModel):
    name: str
    value: dict = Field(default_factory=dict)
    change_note: str = Field("created", min_length=3, max_length=500)
    provider_type: str | None = None
    kind: str | None = None
    provider: str | None = None
    description: str | None = Field(None, max_length=512)
    credentials: dict[str, str] | None = None
    enabled: bool = True
    strategy_type: str | None = None


class EnabledBody(BaseModel):
    enabled: bool
    change_note: str = Field("toggled", min_length=3, max_length=500)
    confirm: bool = False


class RollbackBody(BaseModel):
    version: int
    change_note: str | None = None
    confirm: bool = False


class CredentialsBody(BaseModel):
    credentials: dict[str, str | None]


@router.get("/config/catalogue")
def catalogue(c=Depends(container)):
    return {"domains": c.config.catalogue(), "hard_limits": {k: str(v) for k, v in HARD_LIMITS.items()},
            "mandatory_agents": sorted(MANDATORY_AGENTS), "strategy_types": type_catalogue(),
            "live_order_path_available": LIVE_ORDER_PATH_AVAILABLE}


@router.get("/config/audit")
def audit(domain: str | None = None, name: str | None = None, action: str | None = None, outcome: str | None = None,
          limit: int = Query(200, le=2000), c=Depends(container)):
    return c.config.audit_log(domain, name, action, outcome, limit)


@router.get("/config/pending")
def pending(c=Depends(container)):
    return c.engine.pending_config()


@router.get("/config/schema/{domain}")
def type_schema(domain: str, type: str | None = None, c=Depends(container)):  # noqa: A002
    try:
        return c.config.schema(domain, type_=type)
    except ConfigError as e:
        _raise(e)


@router.get("/config/{domain}")
def list_domain(domain: str, c=Depends(container)):
    try:
        return c.config.list(domain)
    except ConfigError as e:
        _raise(e)


@router.post("/config/{domain}")
def create(domain: str, body: CreateBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.create(domain, body.name, body.value, p, body.change_note, provider_type=body.provider_type,
                               kind=body.kind, provider=body.provider, description=body.description,
                               credentials=body.credentials, enabled=body.enabled, strategy_type=body.strategy_type)
    except ConfigError as e:
        _raise(e)


@router.get("/config/{domain}/{name}")
def get_one(domain: str, name: str, c=Depends(container)):
    try:
        out = c.config.get(domain, name)
        out["schema"] = c.config.schema(domain, name)
        return out
    except ConfigError as e:
        _raise(e)


@router.put("/config/{domain}/{name}")
def update(domain: str, name: str, body: UpdateBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.update(domain, name, body.value, p, body.change_note, body.confirm, body.expected_version)
    except ConfigError as e:
        _raise(e)


@router.post("/config/{domain}/{name}/enabled")
def set_enabled(domain: str, name: str, body: EnabledBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.set_enabled(domain, name, body.enabled, p, body.change_note, body.confirm)
    except ConfigError as e:
        _raise(e)


@router.post("/config/{domain}/{name}/rollback")
def rollback(domain: str, name: str, body: RollbackBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.rollback(domain, name, body.version, p, body.change_note, body.confirm)
    except ConfigError as e:
        _raise(e)


@router.put("/config/{domain}/{name}/credentials")
def set_credentials(domain: str, name: str, body: CredentialsBody, c=Depends(container),
                    p: Principal = Depends(require_admin)):
    try:
        return c.config.set_credentials(domain, name, body.credentials, p)
    except ConfigError as e:
        _raise(e)


@router.get("/config/{domain}/{name}/versions")
def versions(domain: str, name: str, c=Depends(container)):
    try:
        return c.config.versions(domain, name)
    except ConfigError as e:
        _raise(e)


@router.delete("/config/{domain}/{name}")
def delete(domain: str, name: str, confirm: bool = False, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.delete(domain, name, p, confirm)
    except ConfigError as e:
        _raise(e)


class RoleBody(BaseModel):
    role: Literal["primary", "fallback", "standby", "supplementary"]
    confirm: bool = False


@router.post("/config/{domain}/{name}/role")
def set_role(domain: str, name: str, body: RoleBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.set_role(domain, name, body.role, p, body.confirm)
    except ConfigError as e:
        _raise(e)


# ------------------------------------------------------------------ trading modes
@router.get("/trading-mode")
def trading_mode(c=Depends(container)):
    st = c.engine.status()
    running_bt = sum(1 for t in c.backtest_tasks.values() if not t.done())
    paper = c.config.get("trading_mode", "paper")
    live = c.config.get("trading_mode", "live")
    active = "PAPER" if st["state"] in ("RUNNING", "PAUSED", "HALTED") else ("BACKTESTING" if running_bt else "IDLE")
    return {"active_mode": active, "engine": st, "backtests_running": running_bt,
            "modes": {"paper": paper, "backtesting": c.config.get("trading_mode", "backtesting"),
                      "live": {**live, "available": False, "live_order_path_available": LIVE_ORDER_PATH_AVAILABLE,
                               "reason": "Live trading is technically disabled in this release: there is no live "
                                         "order code, and LIVE_TRADING_ENABLED is rejected at startup."}}}


class LiveRequest(BaseModel):
    confirm: bool = False
    broker_account: str | None = None
    attest_algo_id_registered: bool = False
    attest_static_ip_whitelisted: bool = False
    attest_regulatory_review_done: bool = False


@router.post("/trading-mode/live/activation-request")
async def live_activation_request(body: LiveRequest, c=Depends(container), p: Principal = Depends(require_admin)):
    """Runs every gate a future live activation would need and records the attempt. Always denied in
    this release, because the backend has no live order path."""
    from app.services.provider_tests import test_market_data

    cfg = c.config.get_value("trading_mode", "live")
    checks = [
        {"name": "backend_authorization", "passed": bool(c.settings.live_trading_enabled and LIVE_ORDER_PATH_AVAILABLE),
         "detail": "LIVE_TRADING_ENABLED=false and no live order path exists in this release"},
    ]
    dhan = next((x for x in c.config.list("market_data_provider") if x["provider_type"] == "dhan"), None)
    if dhan and dhan.get("credentials_set"):
        res = await test_market_data("dhan", dhan["value"], c.config.credentials("market_data_provider", dhan["name"]))
        checks.append({"name": "broker_authentication", "passed": res["ok"], "detail": res["detail"]})
    else:
        checks.append({"name": "broker_authentication", "passed": False, "detail": "no broker credentials configured"})
    checks.append({"name": "regulatory_and_broker_eligibility",
                   "passed": body.attest_algo_id_registered and body.attest_static_ip_whitelisted and
                   body.attest_regulatory_review_done,
                   "detail": "requires exchange Algo-ID, static-IP whitelisting and a documented SEBI/NSE review"})
    risk_ok = cfg["capital_allocation"] > 0 and 0 < cfg["max_daily_loss"] <= cfg["capital_allocation"] * 0.03 and \
        0 < cfg["max_per_trade_risk"] <= cfg["capital_allocation"] * 0.01
    checks.append({"name": "valid_risk_configuration", "passed": risk_ok,
                   "detail": f"capital {cfg['capital_allocation']}, max daily loss {cfg['max_daily_loss']}, "
                             f"per-trade risk {cfg['max_per_trade_risk']} (hard caps 3% / 1%)"})
    checks.append({"name": "explicit_user_confirmation", "passed": body.confirm, "detail": "confirm=true required"})
    result = {"granted": False, "checks": checks,
              "reason": "Live trading is not available in this release. This request was evaluated and logged only."}
    c.config.audit_action(p, "LIVE_ACTIVATION_REQUESTED", "trading_mode", "live", "DENIED",
                          detail={"checks": checks, "broker_account": body.broker_account})
    return result


@router.post("/trading-mode/live/deactivate")
def live_deactivate(c=Depends(container), p: Principal = Depends(require_admin)):
    c.config.audit_action(p, "LIVE_DEACTIVATION_REQUESTED", "trading_mode", "live", "NO_OP",
                          note="live trading is already disabled")
    return {"live_trading_enabled": False}


class ResetBody(BaseModel):
    confirm: bool = False
    virtual_capital: float | None = Field(None, gt=0)


@router.post("/paper/reset")
def paper_reset(body: ResetBody, c=Depends(container), p: Principal = Depends(require_admin)):
    from app.paper_trading.engine import EngineError

    if not body.confirm:
        raise HTTPException(409, {"code": "CONFIRMATION_REQUIRED", "message": "resetting the virtual portfolio",
                                  "details": ["a fresh virtual portfolio starts; history is kept"]})
    if body.virtual_capital is not None:
        cur = c.config.get("trading_mode", "paper")
        if cur["value"]["virtual_capital"] != body.virtual_capital:
            try:
                c.config.update("trading_mode", "paper", {**cur["value"], "virtual_capital": body.virtual_capital}, p,
                                "capital set during portfolio reset", confirm=True)
            except ConfigError as e:
                _raise(e)
    try:
        return c.engine.reset_portfolio(p, body.virtual_capital)
    except EngineError as e:
        raise HTTPException(409, str(e)) from e


@router.get("/paper/history")
def paper_history(db: Session = Depends(get_db)):
    sessions = db.scalars(select(PaperTradingSession).order_by(PaperTradingSession.id.desc()).limit(100)).all()
    out = []
    for r in sessions:
        agg = db.execute(select(func.count(Trade.id), func.coalesce(func.sum(Trade.net_pnl), 0),
                                func.sum(case((Trade.net_pnl > 0, 1), else_=0)))
                         .where(Trade.session_id == r.id)).one()
        pf = db.scalar(select(Portfolio).where(Portfolio.session_id == r.id))
        out.append({"id": r.id, "status": r.status, "data_source": r.data_source, "started_at": r.started_at.isoformat(),
                    "stopped_at": r.stopped_at.isoformat() if r.stopped_at else None,
                    "strategy": f"{r.strategy_code} v{r.strategy_version}", "config_snapshot": r.trading_config_version,
                    "validation_eligible": r.is_validation_eligible, "trades": int(agg[0] or 0),
                    "net_pnl": round(float(agg[1] or 0), 2), "wins": int(agg[2] or 0),
                    "initial_capital": pf.initial_capital if pf else None, "notes": r.notes})
    return out


# ------------------------------------------------------------------ strategies
class StrategyCreate(BaseModel):
    code: str = Field(..., pattern=r"^[A-Z0-9_]{2,32}$")
    strategy_type: str
    label: str | None = None
    params: dict = Field(default_factory=dict)
    change_note: str = Field("created from template", min_length=3)


@router.get("/strategies")
def strategies(c=Depends(container)):
    out = []
    for st in c.config.list("strategy"):
        st["versions"] = c.config.versions("strategy", st["name"])
        out.append(st)
    return out


@router.get("/strategies/types")
def strategy_types():
    return type_catalogue()


@router.post("/strategies")
def create_strategy(body: StrategyCreate, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.create("strategy", body.code, body.params, p, body.change_note,
                               strategy_type=body.strategy_type, description=body.label or body.code)
    except ConfigError as e:
        _raise(e)


class ConfirmBody(BaseModel):
    confirm: bool = False
    change_note: str | None = None


@router.post("/strategies/{code}/activate")
def activate_strategy(code: str, body: ConfirmBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.activate_strategy(code, p, body.confirm, body.change_note)
    except ConfigError as e:
        _raise(e)


# ------------------------------------------------------------------ universe
@router.post("/universe/{name}/activate")
def activate_universe(name: str, body: ConfirmBody, c=Depends(container), p: Principal = Depends(require_admin)):
    try:
        return c.config.activate_universe(name, p, body.confirm)
    except ConfigError as e:
        _raise(e)


@router.post("/universe/{name}/validate")
def validate_universe(name: str, c=Depends(container), p: Principal = Depends(require_operator),
                      db: Session = Depends(get_db)):
    from app.database.models import TradingUniverse
    from app.universe.eligibility import validate_symbols

    u = c.config.get("universe", name)
    prim = next((x for x in c.config.list("market_data_provider")
                 if x["enabled"] and x["value"].get("role") == "primary"), None)
    rep = validate_symbols(db, u["value"]["symbols"], u["value"]["filters"],
                           require_dhan_id=bool(prim and prim["provider_type"] == "dhan"))
    row = db.scalar(select(TradingUniverse).where(TradingUniverse.name == name))
    row.eligibility, row.validated_at = rep, datetime.now(UTC).replace(tzinfo=None)
    db.commit()
    c.config.audit_action(p, "UNIVERSE_VALIDATED", "universe", name, "APPLIED", detail=rep["counts"])
    return rep


INDEX_URLS = {"NIFTY50": "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv",
              "NIFTY_NEXT50": "https://www.niftyindices.com/IndexConstituent/ind_niftynext50list.csv"}


@router.post("/universe/{name}/refresh-constituents")
async def refresh_constituents(name: str, body: ConfirmBody, c=Depends(container), p: Principal = Depends(require_admin),
                               db: Session = Depends(get_db)):
    import csv
    import io

    if name not in INDEX_URLS:
        raise HTTPException(422, "only NIFTY50 and NIFTY_NEXT50 have an official constituent source")
    try:
        async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "Mozilla/5.0"}) as cl:
            r = await cl.get(INDEX_URLS[name])
            r.raise_for_status()
    except Exception as e:
        raise HTTPException(502, f"could not download constituents: {type(e).__name__}") from e
    rows = [x for x in csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))) if x.get("Symbol")]
    if len(rows) < 40:
        raise HTTPException(502, f"unexpected constituent file ({len(rows)} rows)")
    for x in rows:
        sym = x["Symbol"].strip().upper()
        if db.scalar(select(Stock).where(Stock.symbol == sym)) is None:
            db.add(Stock(symbol=sym, name=x["Company Name"].strip(), sector=x.get("Industry"), isin=x.get("ISIN Code"),
                         aliases=[x["Company Name"].lower().replace(" ltd.", "").replace(" limited", "").strip()]))
    db.commit()
    cur = c.config.get("universe", name)
    new = {**cur["value"], "symbols": [x["Symbol"].strip().upper() for x in rows],
           "source": f"{INDEX_URLS[name]} (downloaded {datetime.now(UTC).date()})"}
    try:
        return c.config.update("universe", name, new, p, body.change_note or "refreshed official constituents",
                               body.confirm)
    except ConfigError as e:
        _raise(e)


@router.get("/stocks")
def stocks(q: str | None = None, limit: int = Query(50, le=500), db: Session = Depends(get_db)):
    query = select(Stock).order_by(Stock.symbol).limit(limit)
    if q:
        query = query.where(Stock.symbol.like(f"{q.upper()}%"))
    return [{"symbol": s.symbol, "name": s.name, "sector": s.sector, "dhan_mapped": bool(s.dhan_security_id),
             "is_index": s.is_index} for s in db.scalars(query)]


class AddStock(BaseModel):
    symbol: str = Field(..., pattern=r"^[A-Za-z0-9&\-]{1,20}$")
    name: str | None = None


@router.post("/stocks")
def add_stock(body: AddStock, c=Depends(container), p: Principal = Depends(require_admin), db: Session = Depends(get_db)):
    sym = body.symbol.upper()
    if db.scalar(select(Stock).where(Stock.symbol == sym)) is not None:
        raise HTTPException(409, "symbol already exists")
    db.add(Stock(symbol=sym, name=body.name or sym, aliases=[(body.name or sym).lower()]))
    db.commit()
    c.config.audit_action(p, "STOCK_ADDED", "universe", sym, "APPLIED",
                          note="unverified listing until the Dhan instrument sync maps it")
    return {"symbol": sym, "dhan_mapped": False}


# ------------------------------------------------------------------ system
@router.get("/system/health")
async def system_health(c=Depends(container)):
    ok, det = db_healthy()
    return {"api": {"ok": True, "version": "0.2.0"}, "database": {"ok": ok, "detail": det,
            "backend": c.settings.database_url.split(":")[0]}, "redis": c.kv.health(),
            "websocket": {"subscribers": len(c.bus._subs), **c.ws_settings},
            "news": c.news.provider_status(), "engine": c.engine.status()["state"],
            "notifications": {"sent": c.notifier.sent, "failed": c.notifier.failed, "last_error": c.notifier.last_error},
            "calendar_years": sorted(c.calendar.years)}


@router.post("/system/notifications/test")
async def notification_test(c=Depends(container), p: Principal = Depends(require_admin)) -> Any:
    res = await c.notifier.send("Test notification from the AI Algo Trading platform (paper only).", "INFO", force=True)
    c.config.audit_action(p, "NOTIFICATION_TEST", "system", "notifications", "APPLIED" if res.get("sent") else "FAILED",
                          detail=res)
    return res
