"""Agent 5: Risk Management. Pure deterministic Python (RiskEngine). No LLM."""
from __future__ import annotations

from app.agents.context import AgentContext
from app.agents.schemas import (
    EvaluationRequest,
    NewsIntelligenceOutput,
    RiskManagementOutput,
    Side,
    TechnicalAnalysisOutput,
    VolatilityLiquidityOutput,
)
from app.risk.engine import RiskEngine, TradeProposal
from app.strategies.base import round_tick


def entry_estimate(side: str, ref: float, bid: float | None, ask: float | None, spread_bps: float,
                   slippage_bps: float, tick: float) -> float:
    """Conservative expected fill: cross the spread, then add slippage."""
    slip = slippage_bps / 1e4
    if side == "LONG":
        base = ask if ask else ref * (1 + spread_bps / 2 / 1e4)
        return round_tick(base * (1 + slip), tick, "up")
    base = bid if bid else ref * (1 - spread_bps / 2 / 1e4)
    return round_tick(base * (1 - slip), tick, "down")


def analyze_risk(req: EvaluationRequest, ctx: AgentContext, technical: TechnicalAnalysisOutput | None,
                 news: NewsIntelligenceOutput | None, vol: VolatilityLiquidityOutput | None) -> RiskManagementOutput:
    out = RiskManagementOutput()
    if technical is None or not technical.ok or technical.signal == Side.NONE or technical.stop_loss is None:
        out.rejection_reasons = ["NO_VALID_TECHNICAL_SIGNAL"]
        return out
    meta = ctx.stock_meta(req.symbol)
    ex = ctx.config.execution
    side = str(technical.signal)
    q = ctx.quote(req.symbol) if req.mode == "paper" else None
    entry = entry_estimate(side, technical.entry_price, q.bid if q else None, q.ask if q else None,
                           ex.assumed_spread_bps, ex.slippage_bps, meta.tick_size)
    dist = abs(technical.entry_price - technical.stop_loss)
    rr = abs(technical.target_price - technical.entry_price) / dist if dist > 0 else 0
    if side == "LONG":
        stop = round_tick(entry - dist, meta.tick_size, "down")
        target = round_tick(entry + rr * dist, meta.tick_size, "up")
    else:
        stop = round_tick(entry + dist, meta.tick_size, "up")
        target = round_tick(entry - rr * dist, meta.tick_size, "down")
    size_factor = news.size_factor if (news is not None and news.ok) else 1.0
    engine = RiskEngine(ctx.config.risk, ctx.config.session, ex)
    res = engine.evaluate(TradeProposal(
        symbol=req.symbol, side=side, entry_price=entry, stop_loss=stop, target_price=target,
        signal_key=req.signal_key, decision_time=req.decision_time, tick_size=meta.tick_size,
        shortable=meta.shortable, avg_volume_1m=vol.avg_volume_1m if vol is not None and vol.ok else None,
        size_factor=size_factor), ctx.account_state())
    out.approved = res.approved
    out.side = Side(side)
    out.position_size = res.position_size
    out.risk_amount = res.risk_amount
    out.entry_price, out.stop_loss, out.target_price = entry, stop, target
    out.reward_risk_ratio, out.gross_reward_risk = res.reward_risk_ratio, res.gross_reward_risk
    out.est_charges_stop, out.est_charges_target = res.est_charges_stop, res.est_charges_target
    out.daily_risk_remaining, out.max_risk_per_trade = res.daily_risk_remaining, res.max_risk_per_trade
    out.rejection_reasons = res.rejection_reasons
    out.notes = res.notes
    return out
