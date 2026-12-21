"""ExecutionGateway: the ONLY path from an APPROVE decision to the PaperBroker.

It re-runs the deterministic risk engine against fresh account state immediately before
submitting, so a stale approval (positions changed while agents were running) cannot slip through.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable

from app.agents.schemas import Decision
from app.core.trading_config import TradingConfig
from app.execution.paper_broker import DuplicateOrderError, PaperBroker
from app.risk.engine import AccountState, RiskEngine, TradeProposal

log = logging.getLogger(__name__)


def _features(state: dict) -> dict:
    t, v, m = state.get("technical"), state.get("volatility"), state.get("market")
    f = dict(t.indicators) if t is not None else {}
    if t is not None:
        f["momentum_score"] = t.momentum_score
    if v is not None:
        f.update(liquidity_score=v.liquidity_score, spread_pct=v.spread_percentage)
    if m is not None:
        f.update(market_trend=m.market_trend, market_strength=m.market_strength, nifty_change_pct=m.nifty_change_pct)
    return f


def entry_order_id(signal_key: str) -> str:
    return "E-" + hashlib.sha1(signal_key.encode()).hexdigest()[:24]


class ExecutionGateway:
    def __init__(self, broker: PaperBroker, config: Callable[[], TradingConfig],
                 account: Callable[[], AccountState], meta: Callable[[str], object],
                 snapshot: Callable[[], int | None] | None = None):
        self.snapshot = snapshot or (lambda: None)
        self.broker = broker
        self.config = config
        self.account = account
        self.meta = meta

    def execute(self, state: dict) -> dict:
        req, risk, dec = state["request"], state.get("risk"), state.get("decision")
        if dec is None or dec.decision != Decision.APPROVE or risk is None or not risk.approved:
            return {"status": "REFUSED", "reason": "decision not APPROVE or risk not approved"}
        cfg = self.config()
        m = self.meta(req.symbol)
        recheck = RiskEngine(cfg.risk, cfg.session, cfg.execution).evaluate(TradeProposal(
            symbol=req.symbol, side=str(risk.side), entry_price=risk.entry_price, stop_loss=risk.stop_loss,
            target_price=risk.target_price, signal_key=req.signal_key, decision_time=self.broker.clock.now(),
            tick_size=getattr(m, "tick_size", 0.05), shortable=getattr(m, "shortable", True),
            avg_volume_1m=state["volatility"].avg_volume_1m if state.get("volatility") is not None else None,
            size_factor=state["news"].size_factor if state.get("news") is not None and state["news"].ok else 1.0,
        ), self.account())
        if not recheck.approved:
            return {"status": "BLOCKED_BY_RISK_RECHECK", "reasons": recheck.rejection_reasons}
        qty = min(risk.position_size, recheck.position_size)
        try:
            o = self.broker.submit_entry(
                client_order_id=entry_order_id(req.signal_key), symbol=req.symbol, side=str(risk.side), quantity=qty,
                ref_price=risk.entry_price, stop=risk.stop_loss, target=risk.target_price, signal_key=req.signal_key,
                meta={"run_id": req.run_id, "strategy_code": req.strategy_code, "strategy_version": req.strategy_version,
                      "planned_rr": risk.reward_risk_ratio, "risk_amount": recheck.risk_amount, "market_regime": state["market"].market_regime
                      if state.get("market") is not None else None, "variant": req.variant,
                      "config_snapshot_version": self.snapshot(),
                      "features": _features(state)})
        except DuplicateOrderError:
            return {"status": "DUPLICATE_ORDER", "client_order_id": entry_order_id(req.signal_key)}
        return {"status": str(o.status), "client_order_id": o.client_order_id, "quantity": qty,
                "reject_reason": o.reject_reason}
