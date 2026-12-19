"""Readiness checks that gate the start of the 60-day validation program."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.clock import CalendarNotLoadedError
from app.database.models import Strategy
from app.database.session import db_healthy


def _c(name, passed, detail, critical=True):
    return {"name": name, "passed": bool(passed), "detail": detail, "critical": critical}


def run_readiness_checks(settings, session_factory, engine, news_service, kv, calendar) -> dict:
    checks = []
    checks.append(_c("execution_mode_paper_only", not settings.live_trading_enabled and settings.paper_trading_enabled,
                     "PAPER_TRADING_ENABLED=true, LIVE_TRADING_ENABLED=false"))
    ok, det = db_healthy()
    checks.append(_c("database", ok, det))
    now = datetime.now(UTC)
    try:
        today = engine.clock.now_ist().date() if engine else now.date()
        calendar.ensure_loaded(today)
        checks.append(_c("nse_calendar_current_year", True, f"{today.year} loaded"))
    except CalendarNotLoadedError as e:
        checks.append(_c("nse_calendar_current_year", False, str(e)))
    end = (now + timedelta(days=60)).date()
    checks.append(_c("nse_calendar_covers_60_days", calendar.is_loaded(end),
                     f"{end.year} {'loaded' if calendar.is_loaded(end) else 'NOT loaded: engine will refuse to trade on unknown dates until the official list is added'}",
                     critical=False))
    running = engine is not None and engine.broker is not None and str(engine.state) in ("RUNNING", "PAUSED")
    checks.append(_c("paper_engine_running", running, str(engine.state) if engine else "no engine"))
    real = running and engine.data_source == "dhan"
    checks.append(_c("real_market_data_source", real, f"data source = {engine.data_source if engine else None} "
                     "(mock / replay data cannot start the validation)"))
    prov = engine.provider.status if (engine and engine.provider) else None
    fresh = bool(prov and prov.connected and prov.last_message_at and now - prov.last_message_at < timedelta(seconds=60))
    checks.append(_c("market_data_connected_and_fresh", fresh,
                     "connected, last message < 60s" if fresh else f"provider status: {prov.to_dict() if prov else None}"))
    if running:
        unmapped = [s for s in engine.config.watchlist if s not in getattr(engine, "security_ids", {})]
        checks.append(_c("watchlist_mapped_to_dhan_ids", not unmapped, f"unmapped: {unmapped}" if unmapped else "all mapped"))
    nstat = news_service.provider_status() if news_service else "UNAVAILABLE"
    real_news = bool(news_service and any(not p.is_mock for p in news_service.providers))
    checks.append(_c("news_provider_available", nstat == "AVAILABLE" and real_news,
                     f"status={nstat}, real provider configured={real_news}"))
    with session_factory() as s:
        enabled = s.scalars(select(Strategy).where(Strategy.enabled.is_(True))).all()
    checks.append(_c("single_non_experimental_strategy", len(enabled) == 1 and not enabled[0].experimental,
                     ", ".join(f"{x.code}{'(experimental)' if x.experimental else ''}" for x in enabled) or "none"))
    if running:
        issues = engine.broker.reconcile()
        checks.append(_c("broker_reconciliation", not issues, "; ".join(issues) or "consistent"))
        checks.append(_c("kill_switch_off", not engine.broker.kill_switch, "kill switch is off"))
        cfg = engine.config
        checks.append(_c("risk_limits_sane", cfg.risk.min_reward_risk >= 2.0 and cfg.risk.risk_per_trade_pct <= 0.25
                         and cfg.risk.max_position_notional_pct <= 100,
                         f"min_rr={cfg.risk.min_reward_risk}, risk/trade={cfg.risk.risk_per_trade_pct}%"))
    rh = kv.health() if kv else {"ok": False}
    checks.append(_c("redis", rh.get("ok"), rh.get("backend"), critical=False))
    ready = all(c["passed"] for c in checks if c["critical"])
    return {"ready": ready, "checked_at": now.isoformat(), "checks": checks}
