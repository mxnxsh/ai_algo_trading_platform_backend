"""Versioned configuration storage. Every change creates a new version; nothing is edited in place."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.clock import as_db
from app.core.trading_config import TradingConfig
from app.database.models import RiskEvent, Strategy, StrategyConfig, TradingConfigVersion, ValidationProgram
from app.strategies.registry import validate_params


def active_trading_config(s: Session) -> tuple[int, TradingConfig]:
    row = s.scalar(select(TradingConfigVersion).where(TradingConfigVersion.is_active.is_(True))
                   .order_by(TradingConfigVersion.version.desc()))
    if row is None:
        return 0, TradingConfig()
    return row.version, TradingConfig.model_validate(row.config)


def _validation_active(s: Session) -> ValidationProgram | None:
    return s.scalar(select(ValidationProgram).where(ValidationProgram.status == "ACTIVE"))


def update_trading_config(s: Session, new: TradingConfig, actor: str, note: str | None) -> int:
    ver = (s.scalar(select(func.max(TradingConfigVersion.version))) or 0) + 1
    s.execute(update(TradingConfigVersion).values(is_active=False))
    s.add(TradingConfigVersion(version=ver, config=new.model_dump(mode="json"), is_active=True,
                               change_note=note, created_by=actor))
    prog = _validation_active(s)
    s.add(RiskEvent(ts=as_db(datetime.now(UTC)), event_type="TRADING_CONFIG_CHANGED", severity="WARN" if prog else "INFO",
                    detail={"version": ver, "note": note, "actor": actor,
                            "during_validation_program": prog.id if prog else None}))
    s.flush()
    return ver


def active_strategy(s: Session, code: str | None = None) -> tuple[Strategy, StrategyConfig]:
    q = select(Strategy)
    q = q.where(Strategy.code == code) if code else q.where(Strategy.enabled.is_(True)).order_by(Strategy.id)
    st = s.scalar(q)
    if st is None:
        raise LookupError("no enabled strategy")
    cfg = s.scalar(select(StrategyConfig).where(StrategyConfig.strategy_id == st.id, StrategyConfig.is_active.is_(True))
                   .order_by(StrategyConfig.version.desc()))
    if cfg is None:
        raise LookupError(f"strategy {st.code} has no active config")
    return st, cfg


def update_strategy_params(s: Session, code: str, params: dict, actor: str, note: str | None) -> int:
    st = s.scalar(select(Strategy).where(Strategy.code == code))
    if st is None:
        raise LookupError(code)
    clean = validate_params(code, params)
    ver = (s.scalar(select(func.max(StrategyConfig.version)).where(StrategyConfig.strategy_id == st.id)) or 0) + 1
    s.execute(update(StrategyConfig).where(StrategyConfig.strategy_id == st.id).values(is_active=False))
    s.add(StrategyConfig(strategy_id=st.id, version=ver, params=clean, is_active=True, change_note=note, created_by=actor))
    prog = _validation_active(s)
    s.add(RiskEvent(ts=as_db(datetime.now(UTC)), event_type="STRATEGY_VERSION_CREATED",
                    severity="WARN" if prog else "INFO",
                    detail={"strategy": code, "version": ver, "note": note, "actor": actor,
                            "during_validation_program": prog.id if prog else None}))
    s.flush()
    return ver


def set_strategy_enabled(s: Session, code: str, enabled: bool, actor: str) -> None:
    st = s.scalar(select(Strategy).where(Strategy.code == code))
    if st is None:
        raise LookupError(code)
    if enabled:
        others = s.scalars(select(Strategy).where(Strategy.enabled.is_(True), Strategy.code != code)).all()
        if others:
            raise ValueError("only one strategy may be enabled at a time until each has been tested independently "
                             f"(currently enabled: {', '.join(o.code for o in others)})")
    st.enabled = enabled
    s.add(RiskEvent(ts=as_db(datetime.now(UTC)), event_type="STRATEGY_ENABLED" if enabled else "STRATEGY_DISABLED",
                    severity="INFO", detail={"strategy": code, "actor": actor}))
