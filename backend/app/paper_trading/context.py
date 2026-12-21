"""AgentContext for live paper trading: DB-backed dedupe and audit trail."""
from __future__ import annotations

import logging
import time
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.agents.frame_context import FrameContext
from app.agents.schemas import AgentOutput
from app.core.clock import as_db
from app.database.models import AgentDecision, AgentRun, RiskEvent, Stock, TradingSignal

log = logging.getLogger(__name__)


class PaperAgentContext(FrameContext):
    def __init__(self, *a, session_factory, session_id: int, kv=None, bus=None, gateway=None, **k):
        super().__init__(*a, **k)
        self.sf = session_factory
        self.session_id = session_id
        self.kv = kv
        self.bus = bus
        self.gateway = gateway
        self.waits: dict[str, tuple] = {}
        self.latest_runs: dict[str, dict] = {}
        self.snapshot_version: int | None = None
        self._t0: dict[str, float] = {}

    # ---------------- dedupe (Redis fast path + DB unique constraint as the source of truth)
    def claim_signal(self, signal_key: str, attempt: int) -> bool:
        if attempt > 1:
            return signal_key in self.waits
        if self.kv is not None and not self.kv.set_if_absent(f"signal:{signal_key}", "1", ttl_seconds=86400):
            return False
        return True  # DB uniqueness enforced in register_signal

    def register_signal(self, req, entry=None, stop=None, target=None) -> bool:
        with self.sf() as s:
            sid = s.scalar(select(Stock.id).where(Stock.symbol == req.symbol))
            if s.scalar(select(TradingSignal.id).where(TradingSignal.signal_key == req.signal_key)) is not None:
                return False
            s.add(TradingSignal(signal_key=req.signal_key, session_id=self.session_id, stock_id=sid,
                                strategy_code=req.strategy_code, strategy_version=req.strategy_version,
                                side=str(req.side_hint), bar_ts=as_db(req.bar_ts), entry_price=entry, stop_loss=stop,
                                target_price=target, status="CANDIDATE", decision_run_id=req.run_id,
                                data_source=req.data_source, config_snapshot_version=self.snapshot_version))
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                return False
        return True

    def start_run(self, req) -> None:
        self._t0[req.run_id] = time.perf_counter()
        with self.sf() as s:
            s.add(AgentRun(id=req.run_id, signal_key=req.signal_key, attempt=req.attempt, symbol=req.symbol,
                           strategy_code=req.strategy_code, strategy_version=req.strategy_version,
                           bar_ts=as_db(req.bar_ts), mode=req.mode, data_source=req.data_source,
                           session_id=self.session_id, status="RUNNING", started_at=as_db(self.now()),
                           config_snapshot_version=self.snapshot_version,
                           summary={"request": req.model_dump(mode="json")}))
            s.commit()

    def finish_run(self, req, state: dict, started: datetime, error: str | None = None) -> None:
        dec = state.get("decision") if state else None
        with self.sf() as s:
            run = s.get(AgentRun, req.run_id)
            if run is None:
                return
            fin = self.now()
            run.status = "FAILED" if error else "COMPLETED"
            run.decision = str(dec.decision) if dec else "REJECT"
            run.finished_at = as_db(fin)
            t0 = self._t0.pop(req.run_id, None)  # wall clock (the engine clock may be simulated)
            run.duration_ms = round((time.perf_counter() - t0) * 1000, 1) if t0 else None
            run.summary = {**(run.summary or {}), "trace": state.get("trace") if state else None,
                           "failed_checks": dec.failed_checks if dec else ["run_failed"],
                           "reasoning": dec.reasoning_summary if dec else error, "execution": state.get("execution") if state else None}
            sig = s.scalar(select(TradingSignal).where(TradingSignal.signal_key == req.signal_key))
            if sig:
                sig.status = {"APPROVE": "APPROVED", "WAIT": "WAIT"}.get(run.decision, "REJECTED")
                sig.rejection_reasons = dec.failed_checks if dec else ["run_failed"]
                risk = state.get("risk") if state else None
                if risk is not None and risk.entry_price:
                    sig.entry_price, sig.stop_loss, sig.target_price = risk.entry_price, risk.stop_loss, risk.target_price
            s.commit()
        self.latest_runs[req.symbol] = {"run_id": req.run_id, "decision": run.decision, "signal_key": req.signal_key}

    # ---------------- audit
    def audit(self, run_id: str, output: AgentOutput, started: datetime, finished: datetime) -> None:
        payload = output.model_dump(mode="json")
        try:
            with self.sf() as s:
                s.add(AgentDecision(run_id=run_id, agent_name=output.agent, status=str(output.status),
                                    recommendation=output.summary_recommendation(), confidence=output.summary_confidence(),
                                    output=payload, error=output.error, attempts=output.attempts,
                                    duration_ms=output.duration_ms, started_at=as_db(started), finished_at=as_db(finished)))
                s.commit()
        except Exception:  # audit failure must be visible but must not approve anything
            log.exception("audit write failed for run %s", run_id)
        if self.bus:
            self.bus.publish("agent", {"run_id": run_id, "agent": output.agent, "status": str(output.status),
                                       "recommendation": output.summary_recommendation(),
                                       "confidence": output.summary_confidence(), "duration_ms": output.duration_ms,
                                       "error": output.error, "reasons": output.rejection_reasons[:5]})

    # ---------------- routing side effects
    async def execute(self, state: dict) -> dict:
        res = self.gateway.execute(state) if self.gateway else {"status": "NO_GATEWAY"}
        if res.get("status") not in ("OPEN", "FILLED", "PARTIALLY_FILLED"):
            with self.sf() as s:
                s.add(RiskEvent(session_id=self.session_id, ts=as_db(self.now()), event_type="EXECUTION_BLOCKED",
                                severity="WARN", symbol=state["request"].symbol, signal_key=state["request"].signal_key,
                                detail=res))
                s.commit()
        return res

    async def on_rejected(self, state: dict) -> None:
        self.waits.pop(state["request"].signal_key, None)

    async def on_wait(self, state: dict) -> None:
        r = state["request"]
        self.waits[r.signal_key] = (r, r.attempt)
