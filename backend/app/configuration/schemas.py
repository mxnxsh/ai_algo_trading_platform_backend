"""Validated schemas for every configuration domain. Unknown keys are rejected everywhere.

Defaults here are only used to SEED the database on first start; at runtime every value is read
from MySQL through ConfigService/ConfigResolver.
"""
from __future__ import annotations

from datetime import date as Date
from datetime import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------ system
class HolidayEntry(Strict):
    date: Date
    kind: Literal["holiday", "special_session"] = "holiday"
    description: str = Field("", max_length=128)
    open_time: time | None = None
    close_time: time | None = None
    source: str = Field("", max_length=256)

    @model_validator(mode="after")
    def _c(self):
        if self.kind == "special_session" and not (self.open_time and self.close_time):
            raise ValueError("special_session needs open_time and close_time")
        return self


class SystemMarket(Strict):
    exchange: Literal["NSE"] = "NSE"
    timezone: Literal["Asia/Kolkata"] = "Asia/Kolkata"   # NSE logic is IST-only
    market_open: time = time(9, 15)
    market_close: time = time(15, 30)
    confirmed_years: list[int] = Field(default_factory=list, description="years whose official NSE holiday list is loaded")
    holidays: list[HolidayEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _c(self):
        if self.market_open != time(9, 15) or self.market_close != time(15, 30):
            raise ValueError("NSE normal session is 09:15-15:30 IST; special sessions go in holidays")
        seen = set()
        for h in self.holidays:
            if h.date in seen:
                raise ValueError(f"duplicate calendar date {h.date}")
            seen.add(h.date)
            if h.date.year not in self.confirmed_years:
                raise ValueError(f"{h.date} is in {h.date.year}, which is not listed in confirmed_years")
        return self


class SystemSession(Strict):
    no_entry_before: time = time(9, 30)
    no_entry_after: time = time(14, 45)
    square_off_at: time = time(15, 15)

    @model_validator(mode="after")
    def _c(self):
        if not (self.no_entry_before < self.no_entry_after < self.square_off_at):
            raise ValueError("need no_entry_before < no_entry_after < square_off_at")
        return self


class SystemDataFreshness(Strict):
    max_bar_age_seconds: int = Field(90, ge=10)
    max_quote_age_seconds: int = Field(10, ge=1)
    tick_max_future_seconds: int = Field(5, ge=0, le=60)
    tick_max_age_seconds: int = Field(120, ge=5, le=600)


class SystemWebSocket(Strict):
    heartbeat_seconds: int = Field(25, ge=5, le=120)
    client_queue_size: int = Field(1000, ge=50, le=10000)
    feed_max_backoff_seconds: int = Field(60, ge=5, le=600)


class SystemLogging(Strict):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"


class SystemAgentExecution(Strict):
    default_timeout_seconds: float = Field(5.0, gt=0)
    default_max_retries: int = Field(2, ge=0)
    checkpointing_enabled: bool = True


class SystemNotifications(Strict):
    enabled: bool = False
    min_severity: Literal["WARN", "CRITICAL"] = "CRITICAL"
    channel: Literal["webhook"] = "webhook"
    # the webhook URL is a credential (often contains a token) and is stored encrypted


SYSTEM_SCHEMAS: dict[str, type[Strict]] = {
    "market_calendar": SystemMarket, "session": SystemSession, "data_freshness": SystemDataFreshness,
    "websocket": SystemWebSocket, "logging": SystemLogging, "agent_execution": SystemAgentExecution,
    "notifications": SystemNotifications,
}


# ------------------------------------------------------------------ trading modes
class PaperMode(Strict):
    enabled: bool = True
    virtual_capital: float = Field(100_000.0, gt=0)
    slippage_bps: float = Field(2.0, ge=0, le=100)
    assumed_spread_bps: float = Field(3.0, ge=0, le=100)
    latency_ms: int = Field(250, ge=0, le=10_000)
    max_volume_participation_pct: float = Field(10.0, gt=0, le=100)
    limit_fill_requires_trade_through: Literal[True] = True   # conservative fills are not optional
    brokerage_model: Literal["flat_or_pct", "zero"] = "flat_or_pct"
    brokerage_flat_per_order: float = Field(20.0, ge=0)
    brokerage_pct: float = Field(0.03, ge=0, le=1)
    auto_resume_interrupted: bool = False


class BacktestMode(Strict):
    default_capital: float = Field(100_000.0, gt=0)
    default_slippage_bps: float = Field(2.0, ge=0)
    default_spread_bps: float = Field(3.0, ge=0)
    default_brokerage_model: Literal["flat_or_pct", "zero"] = "flat_or_pct"
    default_news_policy: Literal["reject", "allow_reduced_size", "allow"] = "allow"


class LiveMode(Strict):
    """Draft settings for a FUTURE live review. Cannot be enabled in this release."""
    enabled: Literal[False] = False
    broker_account: str | None = Field(None, max_length=64)
    capital_allocation: float = Field(0.0, ge=0)
    max_daily_loss: float = Field(0.0, ge=0)
    max_per_trade_risk: float = Field(0.0, ge=0)
    max_open_positions: int = Field(1, ge=1, le=5)


TRADING_MODE_SCHEMAS = {"paper": PaperMode, "backtesting": BacktestMode, "live": LiveMode}


# ------------------------------------------------------------------ risk
class RiskSettings(Strict):
    risk_per_trade_pct: float = Field(0.25, gt=0)
    daily_loss_limit_pct: float = Field(1.0, gt=0)
    max_open_positions: int = Field(2, ge=1)
    max_trades_per_day: int = Field(8, ge=1)
    max_consecutive_losses: int = Field(2, ge=1)
    min_reward_risk: float = Field(2.0, gt=0)
    max_holding_minutes: int = Field(15, ge=1)
    min_holding_minutes: int = Field(1, ge=0, le=60)
    max_position_notional_pct: float = Field(100.0, gt=0, description="maximum exposure to one stock, % of capital")
    max_spread_pct: float = Field(0.06, gt=0)
    min_avg_turnover_1m: float = Field(200_000.0, ge=0, description="minimum liquidity: average traded value per minute (Rs)")
    max_liquidity_participation_pct: float = Field(5.0, gt=0)
    allow_short: bool = True
    trailing_enabled: bool = True
    breakeven_at_r: float = Field(1.0, gt=0, le=10)
    trail_atr_mult: float = Field(1.0, gt=0, le=10)

    @model_validator(mode="after")
    def _c(self):
        if self.min_holding_minutes >= self.max_holding_minutes:
            raise ValueError("min_holding_minutes must be below max_holding_minutes")
        return self


# Fields where a HIGHER value means MORE risk (and the reverse list). Used for confirmation prompts.
RISK_INCREASE_IF_HIGHER = {"risk_per_trade_pct", "daily_loss_limit_pct", "max_open_positions", "max_trades_per_day",
                           "max_consecutive_losses", "max_holding_minutes", "max_position_notional_pct", "max_spread_pct",
                           "max_liquidity_participation_pct", "virtual_capital", "slippage_bps_negative"}
RISK_INCREASE_IF_LOWER = {"min_reward_risk", "min_avg_turnover_1m", "min_holding_minutes"}
RISK_INCREASE_IF_ENABLED = {"allow_short"}


# ------------------------------------------------------------------ agents
class MarketAgentParams(Strict):
    abnormal_index_move_pct: float = Field(0.6, gt=0, le=5)
    high_volatility_atr_pct: float = Field(0.25, gt=0, le=5)
    require_market_alignment: bool = True


class TechnicalAgentParams(Strict):
    pass


class NewsAgentParams(Strict):
    unavailable_policy: Literal["reject", "allow_reduced_size", "allow"] = "reject"
    reduced_size_factor: float = Field(0.5, gt=0, le=1)
    lookback_hours: int = Field(72, ge=1, le=720)
    breaking_minutes: int = Field(30, ge=1, le=240)
    high_impact_threshold: float = Field(0.7, ge=0, le=1)
    summarize_min_impact: float = Field(0.6, ge=0, le=1)


class VolatilityAgentParams(Strict):
    min_atr_pct: float = Field(0.08, ge=0)
    max_atr_pct: float = Field(1.2, gt=0)
    max_relative_volume: float = Field(6.0, gt=1)
    max_bar_move_atr: float = Field(3.0, gt=0)

    @model_validator(mode="after")
    def _c(self):
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("min_atr_pct must be below max_atr_pct")
        return self


class RiskAgentParams(Strict):
    pass  # all risk settings live in the risk domain; the calculation is fixed deterministic code


class DecisionAgentParams(Strict):
    max_wait_bars: int = Field(2, ge=0, le=10)
    llm_explanations: bool = False   # plain-language explanation generated AFTER the decision; never changes it


class MonitoringAgentParams(Strict):
    abnormal_adverse_move_atr: float = Field(3.0, gt=0, le=20)


AGENT_PARAM_SCHEMAS: dict[str, type[Strict]] = {
    "market": MarketAgentParams, "technical": TechnicalAgentParams, "news": NewsAgentParams,
    "volatility": VolatilityAgentParams, "risk": RiskAgentParams, "decision": DecisionAgentParams,
    "monitoring": MonitoringAgentParams,
}
AGENT_LABELS = {"market": "Market Analysis Agent", "technical": "Technical Analysis Agent",
                "news": "News Intelligence Agent", "volatility": "Volatility & Liquidity Agent",
                "risk": "Risk Management Agent", "decision": "Final Trade Decision Agent",
                "monitoring": "Trade Monitoring Agent"}


def agent_schema(name: str) -> type[Strict]:
    params_model = AGENT_PARAM_SCHEMAS[name]

    class AgentSettings(Strict):
        enabled: bool = True
        model: str | None = Field(None, description="AI model name (only for agents that support one)")
        fallback_model: str | None = None
        timeout_seconds: float = Field(8.0 if name == "news" else 5.0, gt=0)
        max_retries: int = Field(2, ge=0)
        confidence_threshold: float | None = Field(None, ge=0, le=1)
        params: params_model = Field(default_factory=params_model)

    AgentSettings.__name__ = f"{name.capitalize()}AgentSettings"
    return AgentSettings


# ------------------------------------------------------------------ AI
class AIProviderSettings(Strict):
    base_url: str | None = Field(None, max_length=256)
    organization: str | None = Field(None, max_length=64)


AI_PROVIDER_TYPES = {
    "openai": {"label": "OpenAI", "credentials": ["api_key"], "default_base_url": "https://api.openai.com/v1"},
    "ollama": {"label": "Ollama (local)", "credentials": [], "default_base_url": "http://localhost:11434"},
    "openai_compatible": {"label": "OpenAI-compatible API (e.g. vLLM, LM Studio, Groq)", "credentials": ["api_key"],
                          "default_base_url": None},
    "huggingface_local": {"label": "Local Hugging Face model (FinBERT)", "credentials": [], "default_base_url": None},
}


class AIModelSettings(Strict):
    model_id: str = Field(..., min_length=1, max_length=128)
    temperature: float | None = Field(0.0, ge=0, le=2)
    max_tokens: int = Field(300, ge=16, le=8000)
    timeout_seconds: float = Field(15.0, gt=0, le=120)
    max_retries: int = Field(1, ge=0, le=5)
    fallback_model: str | None = None


# ------------------------------------------------------------------ providers
class DhanProviderSettings(Strict):
    role: Literal["primary", "fallback", "standby"] = "standby"
    ltt_is_ist_epoch: bool = True
    warmup_history_days: int = Field(6, ge=1, le=30)


class MockProviderSettings(Strict):
    role: Literal["primary", "fallback", "standby"] = "standby"
    seed: int = 42
    tick_interval_seconds: float = Field(1.0, ge=0.1, le=60)


class CsvReplayProviderSettings(Strict):
    role: Literal["primary", "fallback", "standby"] = "standby"
    path: str | None = Field(None, max_length=512)
    speed: float = Field(60.0, ge=0, le=100_000)


class SyntheticReplayProviderSettings(Strict):
    role: Literal["primary", "fallback", "standby"] = "standby"
    seed: int = 42
    days: int = Field(2, ge=1, le=20)
    speed: float = Field(60.0, ge=0, le=100_000)


MARKET_DATA_TYPES = {
    "dhan": {"label": "Dhan market data (real)", "schema": DhanProviderSettings, "credentials": ["client_id", "access_token"],
             "is_real": True},
    "csv_replay": {"label": "Historical CSV replay", "schema": CsvReplayProviderSettings, "credentials": [], "is_real": True},
    "mock": {"label": "MOCK random walk (development only)", "schema": MockProviderSettings, "credentials": [],
             "is_real": False},
    "synthetic_replay": {"label": "Synthetic replay (development only)", "schema": SyntheticReplayProviderSettings,
                         "credentials": [], "is_real": False},
}


class FeedsNewsSettings(Strict):
    role: Literal["primary", "fallback", "supplementary"] = "supplementary"
    poll_seconds: int = Field(60, ge=15, le=3600)
    feeds: dict[str, str] = Field(default_factory=dict)


class MarketauxNewsSettings(Strict):
    role: Literal["primary", "fallback", "supplementary"] = "supplementary"
    poll_seconds: int = Field(120, ge=30, le=3600)


class LicensedRssSettings(Strict):
    role: Literal["primary", "fallback", "supplementary"] = "supplementary"
    poll_seconds: int = Field(120, ge=15, le=3600)
    url: str = Field(..., min_length=8, max_length=512)
    source_name: str = Field("licensed feed", max_length=64)
    licence_confirmed: Literal[True] = Field(..., description="you confirm you are licensed to use this feed")


class MockNewsSettings(Strict):
    role: Literal["primary", "fallback", "supplementary"] = "supplementary"
    poll_seconds: int = Field(30, ge=5, le=3600)


NEWS_TYPES = {
    "nse_rss": {"label": "Official NSE announcements (RSS)", "schema": FeedsNewsSettings, "credentials": [], "is_real": True},
    "bse_rss": {"label": "Official BSE announcements (RSS)", "schema": FeedsNewsSettings, "credentials": [], "is_real": True},
    "marketaux": {"label": "Marketaux licensed news API", "schema": MarketauxNewsSettings, "credentials": ["api_token"],
                  "is_real": True},
    "licensed_rss": {"label": "Other licensed RSS/Atom feed", "schema": LicensedRssSettings, "credentials": [],
                     "is_real": True},
    "mock": {"label": "MOCK headlines (development only)", "schema": MockNewsSettings, "credentials": [], "is_real": False},
}


# ------------------------------------------------------------------ universe
class UniverseFilters(Strict):
    min_avg_daily_traded_value: float = Field(500_000_000.0, ge=0, description="Rs per day")
    min_avg_daily_volume: int = Field(200_000, ge=0)
    max_spread_pct: float = Field(0.06, gt=0, le=1)
    min_price: float = Field(50.0, ge=0)
    max_price: float = Field(20_000.0, gt=0)
    min_atr_pct: float = Field(0.05, ge=0, description="1-minute ATR as % of price")
    max_atr_pct: float = Field(1.5, gt=0)

    @model_validator(mode="after")
    def _c(self):
        if self.min_price >= self.max_price:
            raise ValueError("min_price must be below max_price")
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("min_atr_pct must be below max_atr_pct")
        return self


class UniverseValue(Strict):
    symbols: list[str] = Field(default_factory=list, max_length=250)
    source: str = Field("", max_length=256)
    filters: UniverseFilters = Field(default_factory=UniverseFilters)

    @model_validator(mode="after")
    def _c(self):
        import re

        clean = []
        for s in self.symbols:
            s = s.strip().upper()
            if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", s):
                raise ValueError(f"invalid NSE symbol '{s}'")
            if s not in clean:
                clean.append(s)
        self.symbols = clean
        return self


MAX_ACTIVE_SYMBOLS = 150
