"""Resolved runtime configuration consumed by the engine, agents, risk engine and backtester.

This object is ASSEMBLED from the database by `app.configuration.resolver` (risk_configs,
trading_mode_configs, system_configs, agent_configs, trading_universe, strategies) and frozen per
session as a snapshot. Defaults below exist for tests and seeding only. Execution mode is absent on
purpose: it is not configurable.
"""
from __future__ import annotations

from datetime import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown keys (e.g. live_trading_enabled) are rejected


class RiskLimits(_Strict):
    virtual_capital: float = Field(100_000.0, gt=0)
    risk_per_trade_pct: float = Field(0.25, gt=0, le=2.0)
    daily_loss_limit_pct: float = Field(1.0, gt=0, le=5.0)
    max_open_positions: int = Field(2, ge=1, le=10)
    max_trades_per_day: int = Field(8, ge=1, le=50)
    max_consecutive_losses: int = Field(2, ge=1, le=10)
    min_reward_risk: float = Field(2.0, ge=1.0, le=10.0)
    max_position_notional_pct: float = Field(100.0, gt=0, le=100.0)  # no leverage: <= 100% of capital
    allow_short: bool = True
    max_liquidity_participation_pct: float = Field(5.0, gt=0, le=50.0)  # qty vs avg 1m volume
    trailing_enabled: bool = True
    breakeven_at_r: float = Field(1.0, gt=0)
    trail_atr_mult: float = Field(1.0, gt=0)


class SessionConfig(_Strict):
    timezone: str = "Asia/Kolkata"
    no_entry_before: time = time(9, 30)
    no_entry_after: time = time(14, 45)
    square_off_at: time = time(15, 15)
    max_holding_minutes: int = Field(15, ge=1, le=120)
    min_holding_minutes: int = Field(1, ge=0, le=60)


class ExecutionModel(_Strict):
    slippage_bps: float = Field(2.0, ge=0)
    assumed_spread_bps: float = Field(3.0, ge=0)  # used only where no quote exists (backtests)
    latency_ms: int = Field(250, ge=0)
    max_volume_participation_pct: float = Field(10.0, gt=0, le=100)
    limit_fill_requires_trade_through: bool = True
    brokerage_model: Literal["flat_or_pct", "zero"] = "flat_or_pct"
    brokerage_flat_per_order: float = 20.0
    brokerage_pct: float = 0.03  # lower of flat or pct per executed order


class AgentPolicy(_Strict):
    news_unavailable_policy: Literal["reject", "allow_reduced_size", "allow"] = "reject"
    news_reduced_size_factor: float = Field(0.5, gt=0, le=1)
    news_lookback_hours: int = Field(72, ge=1, le=720)
    news_breaking_minutes: int = Field(30, ge=1, le=240)
    news_high_impact_threshold: float = Field(0.7, ge=0, le=1)
    require_market_alignment: bool = True
    max_bar_age_seconds: int = Field(90, ge=10, le=600)
    max_quote_age_seconds: int = Field(10, ge=1, le=120)
    max_wait_bars: int = Field(2, ge=0, le=10)
    min_atr_pct: float = Field(0.08, ge=0)
    max_atr_pct: float = Field(1.2, gt=0)
    max_spread_pct: float = Field(0.06, gt=0)
    min_avg_turnover_1m: float = Field(200_000.0, ge=0)
    max_relative_volume: float = Field(6.0, gt=1)
    max_bar_move_atr: float = Field(3.0, gt=0)
    abnormal_index_move_pct: float = Field(0.6, gt=0)  # single 5m index move
    high_volatility_atr_pct: float = Field(0.25, gt=0)
    abnormal_adverse_move_atr: float = Field(3.0, gt=0)
    min_market_confidence: float = Field(0.0, ge=0, le=1)  # informational by default
    disabled_agents: list[str] = Field(default_factory=list)
    confidence_thresholds: dict[str, float] = Field(default_factory=dict)


class TradingConfig(_Strict):
    risk: RiskLimits = RiskLimits()
    session: SessionConfig = SessionConfig()
    execution: ExecutionModel = ExecutionModel()
    agents: AgentPolicy = AgentPolicy()
    watchlist: list[str] = [
        "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "AXISBANK", "KOTAKBANK",
        "LT", "ITC", "BHARTIARTL", "HINDUNILVR", "BAJFINANCE", "MARUTI", "TATASTEEL",
    ]

    @model_validator(mode="after")
    def _check(self) -> "TradingConfig":
        if self.session.no_entry_after >= self.session.square_off_at:
            raise ValueError("no_entry_after must be earlier than square_off_at")
        if self.agents.min_atr_pct >= self.agents.max_atr_pct:
            raise ValueError("min_atr_pct must be below max_atr_pct")
        return self
