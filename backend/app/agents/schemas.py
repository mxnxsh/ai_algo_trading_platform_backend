"""Structured agent inputs/outputs (Pydantic v2). Every agent returns one of these, never free text."""
from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class AgentStatus(StrEnum):
    OK = "OK"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    SKIPPED = "SKIPPED"


class Side(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"
    NONE = "NONE"


class Decision(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    WAIT = "WAIT"


class AgentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: str
    status: AgentStatus = AgentStatus.OK
    error: str | None = None
    attempts: int = 1
    duration_ms: float | None = None
    rejection_reasons: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == AgentStatus.OK

    def summary_recommendation(self) -> str | None:
        return None

    def summary_confidence(self) -> float | None:
        return None


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    signal_key: str
    attempt: int = 1
    symbol: str
    side_hint: Side
    strategy_code: str
    strategy_version: int
    bar_ts: datetime
    bar_close_ts: datetime
    decision_time: datetime
    mode: str = "paper"              # paper | backtest
    data_source: str = "mock"
    variant: str = "D"               # A..D (backtests); paper always D


# ------------------------------------------------------------------ agent 1
class MarketAnalysisOutput(AgentOutput):
    agent: str = "market"
    market_trend: str = "UNKNOWN"          # BULLISH, BEARISH, SIDEWAYS, UNKNOWN
    market_regime: str = "UNKNOWN"         # TRENDING_UP, TRENDING_DOWN, RANGE, HIGH_VOLATILITY, ABNORMAL, UNKNOWN
    market_strength: float = 0.0           # 0..1
    sector_strength: dict[str, float] = Field(default_factory=dict)   # sector -> % change since open
    breadth: dict[str, float] = Field(default_factory=dict)
    nifty_change_pct: float | None = None
    market_confidence: float = 0.0
    trading_allowed: bool = False
    index_source: str = "none"             # index | universe_proxy | none

    def summary_recommendation(self):
        return "ALLOW" if self.trading_allowed else "BLOCK"

    def summary_confidence(self):
        return self.market_confidence


# ------------------------------------------------------------------ agent 2
class TechnicalAnalysisOutput(AgentOutput):
    agent: str = "technical"
    stock_symbol: str
    signal: Side = Side.NONE
    entry_price: float | None = None
    stop_loss: float | None = None
    target_price: float | None = None
    atr: float | None = None
    trend_confirmation: bool = False
    trend_5m: str = "NONE"
    momentum_score: float = 0.0            # -1..1, sign = direction
    technical_confidence: float = 0.0
    support: float | None = None
    resistance: float | None = None
    conditions: list[dict] = Field(default_factory=list)
    indicators: dict = Field(default_factory=dict)

    def summary_recommendation(self):
        return str(self.signal)

    def summary_confidence(self):
        return self.technical_confidence


# ------------------------------------------------------------------ agent 3
class NewsItemAssessment(BaseModel):
    stock_symbol: str | None
    news_headline: str
    sentiment: str                      # positive, negative, neutral
    sentiment_confidence: float
    sentiment_model: str
    event_category: str
    impact_score: float
    publication_timestamp: datetime
    ingested_at: datetime | None = None
    news_freshness: str                 # BREAKING, RECENT, STALE
    age_minutes: float
    trading_risk: str                   # LOW, MEDIUM, HIGH
    recommendation: str                 # ALLOW, AVOID
    source_url: str | None = None
    source_name: str | None = None
    is_mock: bool = False
    summary: str | None = None


class NewsIntelligenceOutput(AgentOutput):
    agent: str = "news"
    stock_symbol: str
    provider_status: str = "UNKNOWN"     # AVAILABLE, UNAVAILABLE, DEGRADED
    items: list[NewsItemAssessment] = Field(default_factory=list)
    trading_risk: str = "UNKNOWN"        # LOW, MEDIUM, HIGH, UNKNOWN
    recommendation: str = "REJECT"       # ALLOW, ALLOW_REDUCED, REJECT
    size_factor: float = 1.0
    policy_applied: str | None = None
    headline_count: int = 0

    def summary_recommendation(self):
        return self.recommendation


# ------------------------------------------------------------------ agent 4
class VolatilityLiquidityOutput(AgentOutput):
    agent: str = "volatility"
    volatility_level: str = "UNKNOWN"    # LOW, NORMAL, HIGH, EXTREME, UNKNOWN
    atr_pct: float | None = None
    liquidity_score: float = 0.0
    spread_percentage: float | None = None
    spread_source: str = "none"          # quote, assumed, none
    quote_age_seconds: float | None = None
    avg_volume_1m: float | None = None
    avg_turnover_1m: float | None = None
    relative_volume: float | None = None
    execution_risk: str = "HIGH"         # LOW, MEDIUM, HIGH
    market_suitable: bool = False

    def summary_recommendation(self):
        return "SUITABLE" if self.market_suitable else "UNSUITABLE"

    def summary_confidence(self):
        return self.liquidity_score


# ------------------------------------------------------------------ agent 5
class RiskManagementOutput(AgentOutput):
    agent: str = "risk"
    approved: bool = False
    side: Side = Side.NONE
    position_size: int = 0
    risk_amount: float = 0.0
    entry_price: float | None = None
    stop_loss: float | None = None
    target_price: float | None = None
    reward_risk_ratio: float | None = None
    gross_reward_risk: float | None = None
    est_charges_stop: float = 0.0
    est_charges_target: float = 0.0
    daily_risk_remaining: float = 0.0
    max_risk_per_trade: float = 0.0
    notes: list[str] = Field(default_factory=list)

    def summary_recommendation(self):
        return "APPROVED" if self.approved else "REJECTED"


# ------------------------------------------------------------------ agent 6
class DecisionCheck(BaseModel):
    name: str
    passed: bool
    detail: str = ""
    transient: bool = False
    skipped: bool = False   # agent disabled by configuration (only possible for agents the strategy does not require)


class FinalDecisionOutput(AgentOutput):
    agent: str = "decision"
    decision: Decision = Decision.REJECT
    checks: list[DecisionCheck] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    confidence_score: float = 0.0     # informational only; never consulted by checks
    reasoning_summary: str = ""

    def summary_recommendation(self):
        return str(self.decision)

    def summary_confidence(self):
        return self.confidence_score


# ------------------------------------------------------------------ agent 7
class MonitoringOutput(AgentOutput):
    agent: str = "monitoring"
    position_id: int | str
    symbol: str
    action: str = "HOLD"              # HOLD, EXIT, MODIFY_STOP
    reason: str = ""
    new_stop: float | None = None
    last_price: float | None = None
    unrealized_pnl: float | None = None
    holding_minutes: float | None = None
    r_multiple: float | None = None

    def summary_recommendation(self):
        return self.action
