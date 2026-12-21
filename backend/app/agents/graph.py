"""LangGraph orchestration of the trade-decision workflow.

START → dedupe_guard → market ─┬→ technical ─┐
                               ├→ news ──────┼→ aggregate → risk → decision ─┬→ execute
                               └→ volatility ┘                               ├→ log_rejection
          (duplicate / market blocked → aggregate directly)                  └→ schedule_wait → END
"""
from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from app.agents.context import AgentContext
from app.agents.decision_agent import decide
from app.agents.market_agent import analyze_market
from app.agents.news_agent import analyze_news
from app.agents.risk_agent import analyze_risk
from app.agents.runtime import now_utc, run_agent
from app.agents.schemas import (
    AgentStatus,
    Decision,
    EvaluationRequest,
    FinalDecisionOutput,
    MarketAnalysisOutput,
    NewsIntelligenceOutput,
    RiskManagementOutput,
    TechnicalAnalysisOutput,
    VolatilityLiquidityOutput,
)
from app.agents.state import TradeGraphState
from app.agents.technical_agent import analyze_technical
from app.agents.volatility_agent import analyze_volatility


def build_trade_graph(ctx: AgentContext, *, timeout: float = 5.0, news_timeout: float = 8.0, retries: int = 2,
                      inline: bool = False, checkpointer: Any = None,
                      agent_runtime: dict[str, tuple[float, int]] | None = None,
                      disabled_agents: set[str] | None = None):
    """Compile the decision graph. `inline=True` runs agents synchronously (backtests).

    `agent_runtime` maps agent name -> (timeout_seconds, max_retries) from agent_configs.
    `disabled_agents` contains optional agents switched off in configuration; they produce a
    SKIPPED output and the decision engine lists them as skipped checks.
    """
    runtime = dict(agent_runtime or {})
    runtime.setdefault("news", (news_timeout, retries))
    # risk, decision, monitoring and the technical signal source can never be skipped
    disabled = set(disabled_agents or ()) - {"risk", "decision", "monitoring", "technical"}

    async def _node(state, key, fn, failure, t=None):
        req: EvaluationRequest = state["request"]
        started = now_utc()
        tmo, rts = runtime.get(key, (t or timeout, retries))
        if key in disabled:
            out = failure(AgentStatus.SKIPPED, "disabled by configuration")
            out.attempts = 0
        else:
            out = await run_agent(key, fn, failure, timeout=tmo, retries=rts, inline=inline)
        ctx.audit(req.run_id, out, started, now_utc())
        return out

    async def dedupe_guard(state: TradeGraphState):
        req = state["request"]
        dup = not ctx.claim_signal(req.signal_key, req.attempt)
        return {"duplicate": dup, "trace": ["dedupe_guard"]}

    async def market(state: TradeGraphState):
        req = state["request"]
        out = await _node(state, "market", lambda: analyze_market(req, ctx),
                          lambda s, e: MarketAnalysisOutput(status=s, error=e, rejection_reasons=["AGENT_FAILED"]))
        return {"market": out, "trace": ["market"]}

    async def technical(state: TradeGraphState):
        req = state["request"]
        out = await _node(state, "technical", lambda: analyze_technical(req, ctx),
                          lambda s, e: TechnicalAnalysisOutput(stock_symbol=req.symbol, status=s, error=e,
                                                               rejection_reasons=["AGENT_FAILED"]))
        return {"technical": out, "trace": ["technical"]}

    async def news(state: TradeGraphState):
        req = state["request"]
        out = await _node(state, "news", lambda: analyze_news(req, ctx),
                          lambda s, e: NewsIntelligenceOutput(stock_symbol=req.symbol, status=s, error=e,
                                                              recommendation="REJECT",
                                                              rejection_reasons=["AGENT_FAILED"]))
        return {"news": out, "trace": ["news"]}

    async def volatility(state: TradeGraphState):
        req = state["request"]
        out = await _node(state, "volatility", lambda: analyze_volatility(req, ctx),
                          lambda s, e: VolatilityLiquidityOutput(status=s, error=e, rejection_reasons=["AGENT_FAILED"]))
        return {"volatility": out, "trace": ["volatility"]}

    async def aggregate(state: TradeGraphState):
        req = state["request"]
        upd: dict = {"trace": ["aggregate"]}
        skipped = "skipped: duplicate" if state.get("duplicate") else "skipped: market blocked"
        if "technical" not in state:
            upd["technical"] = TechnicalAnalysisOutput(stock_symbol=req.symbol, status=AgentStatus.SKIPPED,
                                                       error=skipped, rejection_reasons=["NOT_EVALUATED"])
        if "news" not in state:
            upd["news"] = NewsIntelligenceOutput(stock_symbol=req.symbol, status=AgentStatus.SKIPPED, error=skipped,
                                                 recommendation="REJECT", rejection_reasons=["NOT_EVALUATED"])
        if "volatility" not in state:
            upd["volatility"] = VolatilityLiquidityOutput(status=AgentStatus.SKIPPED, error=skipped,
                                                          rejection_reasons=["NOT_EVALUATED"])
        if "market" not in state:
            upd["market"] = MarketAnalysisOutput(status=AgentStatus.SKIPPED, error=skipped,
                                                 rejection_reasons=["NOT_EVALUATED"])
        return upd

    async def risk(state: TradeGraphState):
        req = state["request"]
        if state.get("duplicate"):
            out = RiskManagementOutput(status=AgentStatus.SKIPPED, error="duplicate", rejection_reasons=["DUPLICATE_SIGNAL"])
            ctx.audit(req.run_id, out, now_utc(), now_utc())
            return {"risk": out, "trace": ["risk"]}
        out = await _node(state, "risk",
                          lambda: analyze_risk(req, ctx, state.get("technical"), state.get("news"), state.get("volatility")),
                          lambda s, e: RiskManagementOutput(status=s, error=e, rejection_reasons=["AGENT_FAILED"]))
        return {"risk": out, "trace": ["risk"]}

    async def decision(state: TradeGraphState):
        req = state["request"]
        out = await _node(state, "decision",
                          lambda: decide(req, ctx, duplicate=bool(state.get("duplicate")), market=state.get("market"),
                                         technical=state.get("technical"), news=state.get("news"),
                                         volatility=state.get("volatility"), risk=state.get("risk")),
                          lambda s, e: FinalDecisionOutput(status=s, error=e, decision=Decision.REJECT,
                                                           failed_checks=["decision_engine_failed"],
                                                           rejection_reasons=["AGENT_FAILED"],
                                                           reasoning_summary=f"decision engine failed: {e}"))
        # A failed decision engine is always a rejection
        if not out.ok:
            out.decision = Decision.REJECT
        return {"decision": out, "route": str(out.decision), "trace": ["decision"]}

    async def execute(state: TradeGraphState):
        res = await ctx.execute(dict(state))
        return {"execution": res, "trace": ["execute"]}

    async def log_rejection(state: TradeGraphState):
        await ctx.on_rejected(dict(state))
        return {"trace": ["log_rejection"]}

    async def schedule_wait(state: TradeGraphState):
        await ctx.on_wait(dict(state))
        return {"trace": ["schedule_wait"]}

    def after_dedupe(state):
        return "aggregate" if state.get("duplicate") else "market"

    def after_market(state):
        m: MarketAnalysisOutput = state["market"]
        if "market" in disabled:
            return ["technical", "news", "volatility"]
        if state["request"].variant != "A" and (not m.ok or not m.trading_allowed):
            return ["aggregate"]
        return ["technical", "news", "volatility"]

    def after_decision(state):
        d = state["decision"].decision
        return {"APPROVE": "execute", "WAIT": "schedule_wait"}.get(str(d), "log_rejection")

    g = StateGraph(TradeGraphState)
    for name, fn in [("dedupe_guard", dedupe_guard), ("market", market), ("technical", technical), ("news", news),
                     ("volatility", volatility), ("aggregate", aggregate), ("risk", risk), ("decision", decision),
                     ("execute", execute), ("log_rejection", log_rejection), ("schedule_wait", schedule_wait)]:
        g.add_node(name, fn)
    g.add_edge(START, "dedupe_guard")
    g.add_conditional_edges("dedupe_guard", after_dedupe, ["market", "aggregate"])
    g.add_conditional_edges("market", after_market, ["technical", "news", "volatility", "aggregate"])
    g.add_edge(["technical", "news", "volatility"], "aggregate")
    g.add_edge("aggregate", "risk")
    g.add_edge("risk", "decision")
    g.add_conditional_edges("decision", after_decision, ["execute", "log_rejection", "schedule_wait"])
    for n in ("execute", "log_rejection", "schedule_wait"):
        g.add_edge(n, END)
    return g.compile(checkpointer=checkpointer)


async def evaluate(graph, request: EvaluationRequest, thread_id: str | None = None) -> TradeGraphState:
    cfg = {"configurable": {"thread_id": thread_id or request.run_id}}
    return await graph.ainvoke({"request": request, "errors": [], "trace": []}, cfg)


async def resume(graph, thread_id: str) -> TradeGraphState | None:
    """Resume an interrupted run from its last checkpoint (restart recovery)."""
    cfg = {"configurable": {"thread_id": thread_id}}
    snap = await graph.aget_state(cfg)
    if not snap or not snap.values:
        return None
    if not snap.next:
        return snap.values
    return await graph.ainvoke(None, cfg)
