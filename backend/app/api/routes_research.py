"""Configuration (versioned), backtests and validation endpoints."""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import container
from app.core.clock import as_db, from_db
from app.core.security import require_admin, require_operator
from app.database.models import (
    Backtest,
    BacktestTrade,
    ValidationReport,
)
from app.database.session import get_db
from app.validation.program import ValidationError
from app.validation.readiness import run_readiness_checks

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


# ------------------------------------------------------------------ backtests
class BacktestRequest(BaseModel):
    name: str = "backtest"
    kind: Literal["single", "comparative", "split", "walk_forward"] = "single"
    data_source: Literal["csv", "synthetic"] = "csv"
    strategy_code: str | None = None   # default: the active strategy
    strategy_params: dict | None = None
    symbols: list[str] = Field(default_factory=lambda: ["RELIANCE", "HDFCBANK", "INFY", "NIFTY50"])
    start: date | None = None
    end: date | None = None
    initial_capital: float = 100_000
    variant: Literal["A", "B", "C", "D"] = "D"
    slippage_bps: float | None = None
    spread_bps: float | None = None
    brokerage_model: Literal["flat_or_pct", "zero"] | None = None
    news_mode: Literal["none", "db"] = "none"
    news_unavailable_policy: Literal["reject", "allow_reduced_size", "allow"] = "allow"
    train_days: int = 20
    test_days: int = 5
    synthetic_days: int = 20


def _load_frames(req: BacktestRequest, settings):
    from app.core.clock import lenient_calendar
    from app.market_data.csv_provider import CsvHistoricalProvider
    from app.market_data.mock_provider import generate_synthetic_history

    if req.data_source == "synthetic":
        import pandas as pd

        end = req.end or date(2026, 12, 18)
        days = [d.date() for d in pd.bdate_range(end=end, periods=req.synthetic_days)]
        return generate_synthetic_history(req.symbols, days, seed=7), "synthetic", {}
    prov = CsvHistoricalProvider(settings.data_dir / "historical", lenient_calendar())
    frames, quality = {}, {}
    avail = set(prov.available_symbols())
    for s in req.symbols:
        if s.upper() in avail:
            frames[s.upper()] = prov.get_candles(s.upper(), req.start or date(2000, 1, 1), req.end or date(2100, 1, 1))
            quality[s.upper()] = prov.quality[s.upper()].to_dict()
    if not frames:
        raise HTTPException(422, f"no CSV files for {req.symbols} in data/historical/ (see docs/backtesting.md)")
    return frames, "csv", quality


def _bt_cfg(req: BacktestRequest, db: Session):
    """Backtests use the CURRENT database configuration (resolved like a session) plus form overrides."""
    from app.backtesting.engine import BacktestConfig
    from app.configuration.resolver import ResolveError, resolve

    try:
        rc = resolve(db, strategy_code=req.strategy_code)
    except ResolveError as e:
        raise HTTPException(422, str(e)) from e
    tc = rc.trading.model_copy(deep=True)
    if req.slippage_bps is not None:
        tc.execution.slippage_bps = req.slippage_bps
    if req.spread_bps is not None:
        tc.execution.assumed_spread_bps = req.spread_bps
    if req.brokerage_model:
        tc.execution.brokerage_model = req.brokerage_model
    cfg = BacktestConfig(name=req.name, strategy_code=rc.strategy_code, strategy_type=rc.strategy_type,
                         strategy_params=req.strategy_params or rc.strategy_params, strategy_version=rc.strategy_version,
                         symbols=[s.upper() for s in req.symbols], start=req.start, end=req.end,
                         initial_capital=req.initial_capital, variant=req.variant, trading_config=tc,
                         news_mode=req.news_mode, news_unavailable_policy=req.news_unavailable_policy)
    return cfg, {"sources": rc.sources, "overrides": {k: v for k, v in req.model_dump(mode="json").items()
                                                      if k in ("slippage_bps", "spread_bps", "brokerage_model",
                                                               "strategy_params", "news_unavailable_policy")}}


def _save_result(sf, bt_id: int, res, extra: dict | None = None):
    from app.database.models import Backtest as B

    with sf() as s:
        b = s.get(B, bt_id)
        b.status, b.finished_at = "COMPLETED", as_db(datetime.now(UTC))
        b.metrics = {**res.metrics, "agent_stats": res.agent_stats, "notes": res.notes, **(extra or {})}
        b.equity_curve = res.equity_curve[-2000:]
        for t in res.trades:
            s.add(BacktestTrade(backtest_id=bt_id, symbol=t["symbol"], side=t["side"], quantity=t["quantity"],
                                entry_at=as_db(datetime.fromisoformat(t["entry_at"])),
                                exit_at=as_db(datetime.fromisoformat(t["exit_at"])), entry_price=t["entry_price"],
                                exit_price=t["exit_price"], gross_pnl=t["gross_pnl"], charges=t["charges"],
                                net_pnl=t["net_pnl"], exit_reason=t["exit_reason"], market_regime=t.get("regime"),
                                features=t.get("features")))
        s.commit()


async def _run_bt(c, bt_ids: dict, req: BacktestRequest, cfg, frames, quality):
    from app.backtesting import engine as be
    from app.database.models import Backtest as B
    from app.database.session import session_factory

    sf = session_factory()
    nq = (lambda sym, t, h: c.news.query(sym, t, h, status_override="AVAILABLE")) if req.news_mode == "db" else None
    try:
        if req.kind == "single":
            res = await be.run_backtest(cfg, frames, nq)
            _save_result(sf, bt_ids["main"], res, {"data_quality": quality})
        elif req.kind == "comparative":
            out = await be.run_comparative(cfg, frames, nq)
            for v, res in out.items():
                _save_result(sf, bt_ids[v], res, {"data_quality": quality})
        elif req.kind == "split":
            out = await be.run_split_backtests(cfg, frames, nq)
            with sf() as s:
                b = s.get(B, bt_ids["main"])
                b.status, b.metrics, b.finished_at = "COMPLETED", {"splits": out, "data_quality": quality}, as_db(datetime.now(UTC))
                s.commit()
        else:
            out = await be.run_walk_forward(cfg, frames, req.train_days, req.test_days, None, nq)
            with sf() as s:
                b = s.get(B, bt_ids["main"])
                b.status, b.metrics, b.finished_at = "COMPLETED", {"walk_forward": out, "data_quality": quality}, as_db(datetime.now(UTC))
                s.commit()
    except Exception as e:
        log.exception("backtest failed")
        with sf() as s:
            for i in bt_ids.values():
                b = s.get(B, i)
                if b and b.status != "COMPLETED":
                    b.status, b.error = "FAILED", f"{type(e).__name__}: {e}"
            s.commit()


@router.post("/backtests")
async def create_backtest(req: BacktestRequest, db: Session = Depends(get_db), actor=Depends(require_operator),
                          c=Depends(container)):
    frames, source, quality = _load_frames(req, c.settings)
    cfg, snap = _bt_cfg(req, db)
    group = str(uuid.uuid4())
    ids = {}
    variants = list("ABCD") if req.kind == "comparative" else [req.variant]
    for v in variants:
        b = Backtest(name=f"{req.name}" + (f" [{v}]" if req.kind == "comparative" else ""), group_id=group, variant=v,
                     split=req.kind, status="RUNNING", strategy_code=cfg.strategy_code, strategy_version=cfg.strategy_version,
                     params=req.model_dump(mode="json"), symbols=cfg.symbols, start_date=req.start, end_date=req.end,
                     data_source=source, config_snapshot=snap)
        db.add(b)
        db.flush()
        ids[v if req.kind == "comparative" else "main"] = b.id
    db.commit()
    task = asyncio.create_task(_run_bt(c, ids, req, cfg, frames, quality))
    c.backtest_tasks[group] = task
    return {"group_id": group, "backtest_ids": ids, "data_source": source,
            "warning": "SYNTHETIC data: results test the engine only and say nothing about real markets"
            if source == "synthetic" else None}


@router.get("/backtests")
def list_backtests(db: Session = Depends(get_db)):
    rows = db.scalars(select(Backtest).order_by(Backtest.id.desc()).limit(100)).all()
    return [{"id": b.id, "name": b.name, "group_id": b.group_id, "variant": b.variant, "kind": b.split, "status": b.status,
             "data_source": b.data_source, "symbols": b.symbols, "created_at": b.created_at.isoformat(),
             "error": b.error, "headline": None if not b.metrics else {k: b.metrics.get(k) for k in
                                                                       ("trades", "win_rate", "net_pnl", "profit_factor",
                                                                        "max_drawdown_pct", "expectancy")}} for b in rows]


@router.get("/backtests/{bt_id}")
def get_backtest(bt_id: int, db: Session = Depends(get_db)):
    b = db.get(Backtest, bt_id)
    if b is None:
        raise HTTPException(404, "backtest not found")
    trades = db.scalars(select(BacktestTrade).where(BacktestTrade.backtest_id == bt_id).order_by(BacktestTrade.entry_at)).all()
    return {"id": b.id, "name": b.name, "status": b.status, "error": b.error, "variant": b.variant, "kind": b.split,
            "data_source": b.data_source, "params": b.params, "metrics": b.metrics, "equity_curve": b.equity_curve,
            "trades": [{"symbol": t.symbol, "side": t.side, "qty": t.quantity, "entry_at": from_db(t.entry_at).isoformat(),
                        "exit_at": from_db(t.exit_at).isoformat(), "entry": t.entry_price, "exit": t.exit_price,
                        "gross": t.gross_pnl, "charges": t.charges, "net": t.net_pnl, "exit_reason": t.exit_reason,
                        "regime": t.market_regime} for t in trades]}


# ------------------------------------------------------------------ validation
@router.get("/validation/readiness")
def readiness(c=Depends(container)):
    return run_readiness_checks(c.settings, c.validation.sf, c.engine, c.news, c.kv, c.calendar)


@router.get("/validation/status")
def validation_status(c=Depends(container)):
    return c.validation.status()


class ConfirmReq(BaseModel):
    confirm: bool = False
    reason: str | None = None


@router.post("/validation/start")
def validation_start(body: ConfirmReq, c=Depends(container), actor=Depends(require_admin)):
    if not body.confirm:
        raise HTTPException(400, "confirmation required")
    rep = run_readiness_checks(c.settings, c.validation.sf, c.engine, c.news, c.kv, c.calendar)
    try:
        return c.validation.start(rep, c.engine)
    except ValidationError as e:
        raise HTTPException(409, {"error": str(e), "readiness": rep}) from e


@router.post("/validation/abort")
def validation_abort(body: ConfirmReq, c=Depends(container), actor=Depends(require_admin)):
    if not body.confirm:
        raise HTTPException(400, "confirmation required")
    try:
        return c.validation.abort(body.reason or "aborted by admin")
    except ValidationError as e:
        raise HTTPException(409, str(e)) from e


class DailyReq(BaseModel):
    trade_date: date


@router.post("/validation/reports/daily")
def validation_daily(body: DailyReq, c=Depends(container), actor=Depends(require_admin)):
    return c.validation.daily_report(body.trade_date)


@router.post("/validation/reports/final")
def validation_final(c=Depends(container), actor=Depends(require_admin)):
    try:
        return c.validation.final_report()
    except ValidationError as e:
        raise HTTPException(409, str(e)) from e


@router.get("/validation/reports")
def validation_reports(db: Session = Depends(get_db)):
    rows = db.scalars(select(ValidationReport).order_by(ValidationReport.trade_date.desc()).limit(120)).all()
    return [{"id": r.id, "program_id": r.program_id, "type": r.report_type, "trade_date": str(r.trade_date),
             "calendar_day": r.calendar_day, "trading_session_day": r.trading_session_day, "payload": r.payload}
            for r in rows]
