"""Typed LangGraph state. Only serialisable Pydantic models live in state; data access goes through
an AgentContext held in the graph closure (so checkpoints stay small and JSON-safe)."""
from __future__ import annotations

import operator
from typing import Annotated, TypedDict

from app.agents.schemas import (
    EvaluationRequest,
    FinalDecisionOutput,
    MarketAnalysisOutput,
    NewsIntelligenceOutput,
    RiskManagementOutput,
    TechnicalAnalysisOutput,
    VolatilityLiquidityOutput,
)


class TradeGraphState(TypedDict, total=False):
    request: EvaluationRequest
    duplicate: bool
    market: MarketAnalysisOutput
    technical: TechnicalAnalysisOutput
    news: NewsIntelligenceOutput
    volatility: VolatilityLiquidityOutput
    risk: RiskManagementOutput
    decision: FinalDecisionOutput
    execution: dict
    route: str
    errors: Annotated[list[str], operator.add]
    trace: Annotated[list[str], operator.add]
