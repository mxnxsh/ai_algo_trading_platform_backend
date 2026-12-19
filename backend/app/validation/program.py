"""Sixty-day paper-trading validation program and report generator."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import func, select

from app.analytics.metrics import TradeRow, compute_metrics, wilson_ci
from app.backtesting.engine import counterfactual_r
from app.core.clock import IST, as_db, from_db, to_ist
from app.database.models import (
    AgentDecision,
    AgentRun,
    ExecutionLog,
    MarketCandle,
    NewsSentiment,
    PaperTradingSession,
    RiskEvent,
    Stock,
    Trade,
    TradingSignal,
    ValidationProgram,
    ValidationReport,
)

PROGRAM_DAYS = 60
MILESTONES = [
    (1, 10, "Verify data and execution", ["Verify market data", "Verify execution simulator", "Validate agent outputs",
                                          "Fix technical issues"]),
    (11, 20, "Controlled paper trading", ["Start controlled paper trading", "Validate strategy behaviour",
                                          "Monitor signal quality"]),
    (21, 30, "Performance evaluation", ["Evaluate performance", "Analyse losing trades", "Compare strategies"]),
    (31, 45, "Out-of-sample and regimes", ["Continue paper trading", "Out-of-sample evaluation",
                                           "Market-regime performance"]),
    (46, 60, "Final evaluation", ["Final performance evaluation", "Review risk metrics",
                                  "Generate deployment-readiness report"]),
]


class ValidationError(RuntimeError):
    pass


def milestone_for(day: int) -> dict:
    for a, b, name, goals in MILESTONES:
        if a <= day <= b:
            return {"range": [a, b], "name": name, "goals": goals}
    return {"range": [61, None], "name": "Program complete", "goals": ["Review final report"]}


def _day_bounds(d: date) -> tuple[datetime, datetime]:
    lo = datetime.combine(d, datetime.min.time(), IST)
    return as_db(lo), as_db(lo + timedelta(days=1))


def _rows(trades: list[Trade]) -> list[TradeRow]:
    return [TradeRow(t.symbol, t.side, t.entry_at, t.exit_at, t.quantity, t.entry_price, t.exit_price, t.gross_pnl,
                     t.charges, t.net_pnl, t.exit_reason, t.holding_seconds / 60,
                     abs(t.net_pnl / t.r_multiple) if t.r_multiple else None, t.market_regime, t.strategy_code,
                     to_ist(from_db(t.entry_at)).date()) for t in trades]


class ValidationService:
    def __init__(self, session_factory, calendar):
        self.sf = session_factory
        self.calendar = calendar

    # ------------------------------------------------------------------ lifecycle
    def active(self, s) -> ValidationProgram | None:
        return s.scalar(select(ValidationProgram).where(ValidationProgram.status == "ACTIVE"))

    def start(self, readiness: dict, engine) -> dict:
        if not readiness["ready"]:
            failed = [c["name"] for c in readiness["checks"] if c["critical"] and not c["passed"]]
            raise ValidationError(f"readiness checks failed: {', '.join(failed)}")
        with self.sf() as s:
            if self.active(s):
                raise ValidationError("a validation program is already active")
            now = datetime.now(UTC)
            p = ValidationProgram(status="ACTIVE", started_at=as_db(now), start_trade_date=to_ist(now).date(),
                                  strategy_code=engine.strategy_code, strategy_version=engine.strategy_version,
                                  trading_config_version=engine.config_version, readiness=readiness)
            s.add(p)
            s.flush()
            sess = s.get(PaperTradingSession, engine.session_id)
            if sess is not None and sess.data_source == "dhan":
                sess.validation_program_id, sess.is_validation_eligible = p.id, True
            s.commit()
            return self._program_dict(s, p)

    def abort(self, reason: str) -> dict:
        with self.sf() as s:
            p = self.active(s)
            if p is None:
                raise ValidationError("no active program")
            p.status, p.ended_at = "ABORTED", as_db(datetime.now(UTC))
            p.notes = (p.notes or "") + f"\naborted: {reason}"
            s.commit()
            return self._program_dict(s, p)

    def status(self) -> dict:
        with self.sf() as s:
            p = self.active(s) or s.scalar(select(ValidationProgram).order_by(ValidationProgram.id.desc()))
            return {"program": None} if p is None else self._program_dict(s, p)

    def _program_dict(self, s, p: ValidationProgram) -> dict:
        today = datetime.now(UTC).astimezone(IST).date()
        end = to_ist(from_db(p.ended_at)).date() if p.ended_at else today
        cal_day = (end - p.start_trade_date).days + 1
        sessions = self.calendar.trading_days_between(p.start_trade_date, end)
        unknown_years = sorted({y for y in range(p.start_trade_date.year, end.year + 1) if y not in self.calendar.years})
        participated = s.execute(
            select(func.count(func.distinct(Trade.id))).where(Trade.session_id.in_(
                select(PaperTradingSession.id).where(PaperTradingSession.validation_program_id == p.id)))).scalar()
        sess_days = {r.trade_date for r in s.scalars(select(ValidationReport).where(
            ValidationReport.program_id == p.id, ValidationReport.report_type == "daily")).all()}
        changes = s.scalars(select(RiskEvent).where(RiskEvent.event_type.in_(["TRADING_CONFIG_CHANGED",
                                                                              "STRATEGY_VERSION_CREATED"]),
                                                    RiskEvent.ts >= p.started_at)).all()
        return {"program": {
            "id": p.id, "status": p.status, "started_at": from_db(p.started_at).isoformat(),
            "start_trade_date": str(p.start_trade_date), "calendar_day": min(cal_day, 10_000),
            "calendar_days_total": PROGRAM_DAYS, "nse_trading_sessions_elapsed": len(sessions),
            "calendar_years_not_loaded": unknown_years, "sessions_with_daily_report": len(sess_days),
            "trades_so_far": int(participated or 0), "milestone": milestone_for(cal_day),
            "strategy": f"{p.strategy_code} v{p.strategy_version}", "trading_config_version": p.trading_config_version,
            "parameter_changes_during_program": [{"ts": from_db(c.ts).isoformat(), "type": c.event_type,
                                                  "detail": c.detail} for c in changes],
            "complete": cal_day > PROGRAM_DAYS, "live_trading_enabled": False}}

    # ------------------------------------------------------------------ reports
    def _eligible_session_ids(self, s, program_id: int) -> list[int]:
        return list(s.scalars(select(PaperTradingSession.id).where(PaperTradingSession.validation_program_id == program_id,
                                                                   PaperTradingSession.is_validation_eligible.is_(True))))

    def daily_report(self, trade_date: date, program_id: int | None = None, session_ids: list[int] | None = None) -> dict:
        with self.sf() as s:
            p = s.get(ValidationProgram, program_id) if program_id else self.active(s)
            sids = session_ids if session_ids is not None else (self._eligible_session_ids(s, p.id) if p else [])
            lo, hi = _day_bounds(trade_date)
            trades = s.scalars(select(Trade).where(Trade.session_id.in_(sids), Trade.exit_at >= lo, Trade.exit_at < hi)
                               .order_by(Trade.exit_at)).all()
            all_trades = s.scalars(select(Trade).where(Trade.session_id.in_(sids), Trade.exit_at < hi)).all()
            capital = 100_000.0
            day_m = compute_metrics(_rows(trades), capital)
            cum_m = compute_metrics(_rows(all_trades), capital)
            agents = self._agent_analytics(s, sids, lo, hi)
            errors = s.scalars(select(ExecutionLog).where(ExecutionLog.session_id.in_(sids), ExecutionLog.ts >= lo,
                                                          ExecutionLog.ts < hi, ExecutionLog.level != "INFO")).all()
            crit = s.scalars(select(RiskEvent).where(RiskEvent.session_id.in_(sids), RiskEvent.ts >= lo, RiskEvent.ts < hi,
                                                     RiskEvent.severity.in_(["WARN", "CRITICAL"]))).all()
            payload = {
                "trade_date": str(trade_date), "nse_trading_day": self._is_trading(trade_date),
                "day": {k: day_m[k] for k in ("trades", "wins", "losses", "win_rate", "net_pnl", "charges", "profit_factor",
                                               "expectancy", "max_drawdown_pct", "avg_holding_minutes", "by_exit_reason",
                                               "by_symbol")},
                "cumulative": {k: cum_m[k] for k in ("trades", "win_rate", "win_rate_ci95", "net_pnl", "charges",
                                                      "profit_factor", "expectancy", "expectancy_ci95", "max_drawdown_pct",
                                                      "sample_note", "targets", "by_regime")},
                "strategy_performance": cum_m["by_side"], "agents": agents,
                "execution_errors": [{"ts": from_db(e.ts).isoformat(), "type": e.event_type, "msg": e.message} for e in errors][:50],
                "risk_events": [{"ts": from_db(e.ts).isoformat(), "type": e.event_type, "severity": e.severity} for e in crit][:50],
            }
            if p is not None:
                prog = self._program_dict(s, p)["program"]
                payload["milestone"] = prog["milestone"]
                rep = s.scalar(select(ValidationReport).where(ValidationReport.program_id == p.id,
                                                              ValidationReport.report_type == "daily",
                                                              ValidationReport.trade_date == trade_date))
                if rep is None:
                    rep = ValidationReport(program_id=p.id, report_type="daily", trade_date=trade_date,
                                           calendar_day=prog["calendar_day"],
                                           trading_session_day=prog["nse_trading_sessions_elapsed"], payload=payload)
                    s.add(rep)
                else:
                    rep.payload = payload
                s.commit()
            return payload

    def _is_trading(self, d: date):
        try:
            return self.calendar.is_trading_day(d)
        except Exception:
            return None

    def _agent_analytics(self, s, sids: list[int], lo, hi) -> dict:
        runs = s.scalars(select(AgentRun).where(AgentRun.session_id.in_(sids), AgentRun.started_at >= lo,
                                                AgentRun.started_at < hi)).all()
        run_ids = [r.id for r in runs]
        decs = s.scalars(select(AgentDecision).where(AgentDecision.run_id.in_(run_ids))).all() if run_ids else []
        status = Counter(f"{d.agent_name}:{d.status}" for d in decs)
        failed = Counter()
        for r in runs:
            for c in (r.summary or {}).get("failed_checks") or []:
                failed[c] += 1
        decision_counts = Counter(r.decision or r.status for r in runs)
        regimes = Counter((d.output or {}).get("market_regime") for d in decs if d.agent_name == "market")
        trades = {t.signal_id: t for t in s.scalars(select(Trade).where(Trade.session_id.in_(sids), Trade.exit_at >= lo,
                                                                        Trade.exit_at < hi)).all()}
        sigs = s.scalars(select(TradingSignal).where(TradingSignal.session_id.in_(sids), TradingSignal.created_at >= lo,
                                                     TradingSignal.created_at < hi)).all()
        approved = [x for x in sigs if x.status in ("APPROVED", "EXECUTED")]
        rejected = [x for x in sigs if x.status == "REJECTED"]
        fp = sum(1 for x in approved if x.id in trades and trades[x.id].net_pnl <= 0)
        tp = sum(1 for x in approved if x.id in trades and trades[x.id].net_pnl > 0)
        cf_by_check: dict[str, list[float]] = defaultdict(list)
        cf_all = []
        for x in rejected[:300]:
            r = self._counterfactual(s, x)
            if r is None:
                continue
            cf_all.append(r)
            for c in x.rejection_reasons or []:
                cf_by_check[c].append(r)
        news = s.execute(select(NewsSentiment.event_category, func.count()).group_by(NewsSentiment.event_category)).all()
        return {
            "runs": len(runs), "decisions": dict(decision_counts), "agent_status": dict(status),
            "failed_checks": dict(failed), "risk_rejections": failed.get("risk_approved", 0),
            "market_regimes": {str(k): v for k, v in regimes.items()},
            "approved_true_positive": tp, "approved_false_positive": fp,
            "final_decision_precision": round(tp / (tp + fp), 3) if tp + fp else None,
            "rejected_counterfactual": {
                "n": len(cf_all), "false_negative_opportunities": sum(1 for r in cf_all if r > 0),
                "mean_r_gross": round(float(np.mean(cf_all)), 3) if cf_all else None,
                "by_check": {k: {"n": len(v), "mean_r_gross": round(float(np.mean(v)), 3)} for k, v in cf_by_check.items()},
                "note": "post-hoc, gross of costs; positive mean R for a check suggests it rejected good trades"},
            "news_classification": {"by_category": {str(k): v for k, v in news},
                                    "quality": "requires human labelling; no automatic ground truth"},
        }

    def _counterfactual(self, s, sig: TradingSignal) -> float | None:
        if sig.stop_loss is None or sig.target_price is None:
            return None
        rows = s.execute(select(MarketCandle).where(MarketCandle.stock_id == sig.stock_id, MarketCandle.timeframe == "1m",
                                                    MarketCandle.ts >= sig.bar_ts,
                                                    MarketCandle.ts <= sig.bar_ts + timedelta(minutes=20))
                         .order_by(MarketCandle.ts)).scalars().all()
        if len(rows) < 2:
            return None
        df = pd.DataFrame({"open": [r.open for r in rows], "high": [r.high for r in rows], "low": [r.low for r in rows],
                           "close": [r.close for r in rows]},
                          index=pd.DatetimeIndex([from_db(r.ts) for r in rows]))
        return counterfactual_r(df, 0, sig.side, sig.stop_loss, sig.target_price, 15)

    def final_report(self, program_id: int | None = None) -> dict:
        with self.sf() as s:
            p = s.get(ValidationProgram, program_id) if program_id else (self.active(s) or s.scalar(
                select(ValidationProgram).order_by(ValidationProgram.id.desc())))
            if p is None:
                raise ValidationError("no validation program")
            sids = self._eligible_session_ids(s, p.id)
            trades = s.scalars(select(Trade).where(Trade.session_id.in_(sids)).order_by(Trade.exit_at)).all()
            m = compute_metrics(_rows(trades), 100_000.0)
            prog = self._program_dict(s, p)["program"]
            n = m["trades"]
            lo, hi = wilson_ci(m["wins"], n)
            regimes = m["by_regime"]
            robust = [k for k, v in regimes.items() if v["trades"] >= 20 and v["net_pnl"] > 0]
            crit_open = s.scalar(select(func.count(RiskEvent.id)).where(RiskEvent.session_id.in_(sids),
                                                                        RiskEvent.severity == "CRITICAL")) or 0
            # sample needed to estimate win rate within +/-5pp at 95% confidence
            need = math.ceil((1.96 ** 2) * 0.25 / 0.05 ** 2)
            criteria = [
                {"name": "statistically_meaningful_sample", "passed": n >= 300,
                 "detail": f"{n} trades; >=300 recommended (~{need} for +/-5pp win-rate precision)"},
                {"name": "positive_net_expectancy", "passed": bool(m["targets"]["positive_expectancy_significant"]),
                 "detail": f"expectancy {m['expectancy']} (95% CI {m['expectancy_ci95']})"},
                {"name": "profit_factor_above_1_5", "passed": m["targets"]["profit_factor_met"], "detail": str(m["profit_factor"])},
                {"name": "acceptable_drawdown", "passed": m["targets"]["max_drawdown_met"], "detail": f"{m['max_drawdown_pct']}%"},
                {"name": "robust_across_regimes", "passed": len(robust) >= 2,
                 "detail": f"profitable regimes with >=20 trades: {robust or 'none'}"},
                {"name": "no_unresolved_critical_events", "passed": crit_open == 0, "detail": f"{crit_open} CRITICAL risk events"},
                {"name": "program_completed_60_days", "passed": prog["calendar_day"] > PROGRAM_DAYS,
                 "detail": f"calendar day {prog['calendar_day']}, NSE sessions {prog['nse_trading_sessions_elapsed']}"},
                {"name": "execution_and_recovery_tests", "passed": None, "detail": "attach CI test results / manual drill log"},
                {"name": "sebi_nse_requirements_reviewed", "passed": None, "detail": "manual: see docs/risk_management.md#regulatory"},
                {"name": "broker_approval_and_algo_id", "passed": None, "detail": "manual: broker API / exchange algo-ID registration"},
                {"name": "explicit_human_authorisation", "passed": None, "detail": "manual sign-off required"},
            ]
            auto_ok = all(c["passed"] for c in criteria if c["passed"] is not None)
            payload = {
                "program": prog, "generated_at": datetime.now(UTC).isoformat(), "metrics": m,
                "win_rate_ci95": [round(lo, 4), round(hi, 4)],
                "research_targets": {"win_rate": 0.70, "min_rr": 2.0, "profit_factor": 1.5, "max_drawdown_pct": 10.0},
                "live_review_criteria": criteria,
                "automated_criteria_passed": auto_ok,
                "conclusion": ("Automated criteria met; a live deployment REVIEW may be scheduled. Manual items remain."
                               if auto_ok else "Automated criteria NOT met. The strategy has not demonstrated a robust edge."),
                "live_trading": "DISABLED. This release has no live order path. Passing paper trading does not "
                                "guarantee live profitability.",
            }
            today = datetime.now(UTC).astimezone(IST).date()
            rep = s.scalar(select(ValidationReport).where(ValidationReport.program_id == p.id,
                                                          ValidationReport.report_type == "final",
                                                          ValidationReport.trade_date == today))
            if rep is None:
                s.add(ValidationReport(program_id=p.id, report_type="final", trade_date=today,
                                       calendar_day=prog["calendar_day"],
                                       trading_session_day=prog["nse_trading_sessions_elapsed"], payload=payload))
            else:
                rep.payload = payload
            if prog["calendar_day"] > PROGRAM_DAYS and p.status == "ACTIVE":
                p.status, p.ended_at = "COMPLETED", as_db(datetime.now(UTC))
            s.commit()
            return payload


__all__ = ["ValidationService", "ValidationError", "milestone_for", "Stock"]
