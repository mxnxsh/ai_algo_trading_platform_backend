"""Assemble the runtime configuration from the database and freeze it as a snapshot.

The engine and backtester never read individual config tables during a session. They call
`resolve()` once (session start or explicit safe transition) and work from the resulting frozen
`ResolvedConfig`; its snapshot version is stamped on every signal, position, trade and agent run.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import time

from sqlalchemy import func, select

from app.configuration.schemas import (
    AGENT_LABELS,
    PaperMode,
    RiskSettings,
    SystemDataFreshness,
    SystemSession,
    agent_schema,
)
from app.core.trading_config import AgentPolicy, ExecutionModel, RiskLimits, SessionConfig, TradingConfig
from app.database.models import (
    AgentConfig,
    RiskConfig,
    Strategy,
    StrategyConfig,
    SystemConfig,
    TradingConfigVersion,
    TradingModeConfig,
    TradingUniverse,
)


class ResolveError(RuntimeError):
    pass


@dataclass
class ResolvedConfig:
    trading: TradingConfig
    strategy_code: str
    strategy_type: str
    strategy_version: int
    strategy_params: dict
    agents: dict[str, dict]
    universe_name: str
    universe_filters: dict
    paper: dict
    sources: dict[str, int] = field(default_factory=dict)
    snapshot_version: int | None = None

    @property
    def agent_runtime(self) -> dict[str, tuple[float, int]]:
        return {n: (float(a["timeout_seconds"]), int(a["max_retries"])) for n, a in self.agents.items()}

    @property
    def disabled_agents(self) -> set[str]:
        return {n for n, a in self.agents.items() if not a["enabled"]}

    def to_json(self) -> dict:
        return {"trading": self.trading.model_dump(mode="json"), "strategy": {
            "code": self.strategy_code, "type": self.strategy_type, "version": self.strategy_version,
            "params": self.strategy_params}, "agents": self.agents, "universe": {"name": self.universe_name,
            "filters": self.universe_filters}, "paper": self.paper}


def _value(s, model, name: str, schema, default_ok: bool = True) -> tuple[dict, int]:
    row = s.scalar(select(model).where(model.name == name))
    if row is None:
        if not default_ok:
            raise ResolveError(f"missing configuration {model.__tablename__}/{name}")
        return schema().model_dump(mode="json"), 0
    return schema.model_validate(row.value).model_dump(mode="json"), row.version


def resolve(s, strategy_code: str | None = None) -> ResolvedConfig:
    sources: dict[str, int] = {}
    risk, sources["risk/default"] = _value(s, RiskConfig, "default", RiskSettings)
    paper, sources["trading_mode/paper"] = _value(s, TradingModeConfig, "paper", PaperMode)
    sess, sources["system/session"] = _value(s, SystemConfig, "session", SystemSession)
    fresh, sources["system/data_freshness"] = _value(s, SystemConfig, "data_freshness", SystemDataFreshness)

    agents: dict[str, dict] = {}
    for name in AGENT_LABELS:
        row = s.scalar(select(AgentConfig).where(AgentConfig.name == name))
        sch = agent_schema(name)
        if row is None:
            agents[name] = sch().model_dump(mode="json")
            sources[f"agent/{name}"] = 0
        else:
            v = sch.model_validate(row.value).model_dump(mode="json")
            v["enabled"] = bool(v["enabled"] and row.enabled)
            agents[name] = v
            sources[f"agent/{name}"] = row.version

    q = select(Strategy).where(Strategy.code == strategy_code) if strategy_code else \
        select(Strategy).where(Strategy.enabled.is_(True)).order_by(Strategy.id)
    st = s.scalar(q)
    if st is None:
        raise ResolveError("no active strategy: activate one in Strategy Management")
    sc = s.scalar(select(StrategyConfig).where(StrategyConfig.strategy_id == st.id, StrategyConfig.version == st.version))
    if sc is None:
        raise ResolveError(f"strategy {st.code} has no configuration version {st.version}")
    from app.strategies.registry import strategy_class

    cls = strategy_class(st.strategy_type)
    params = cls.params_model.model_validate(sc.params).model_dump(mode="json")
    sources[f"strategy/{st.code}"] = st.version
    missing = [a for a in cls.required_agents if not agents.get(a, {}).get("enabled", True)]
    if missing:
        raise ResolveError(f"strategy {st.code} requires disabled agents: {', '.join(sorted(missing))}")

    uni = s.scalar(select(TradingUniverse).where(TradingUniverse.is_active.is_(True)))
    if uni is None or not (uni.value or {}).get("symbols"):
        raise ResolveError("no active trading universe with symbols")
    sources[f"universe/{uni.name}"] = uni.version

    a = agents
    trading = TradingConfig(
        risk=RiskLimits(
            virtual_capital=paper["virtual_capital"], risk_per_trade_pct=risk["risk_per_trade_pct"],
            daily_loss_limit_pct=risk["daily_loss_limit_pct"], max_open_positions=risk["max_open_positions"],
            max_trades_per_day=risk["max_trades_per_day"], max_consecutive_losses=risk["max_consecutive_losses"],
            # the stricter of the global and strategy minimum applies
            min_reward_risk=max(risk["min_reward_risk"], params.get("min_reward_risk", 0)),
            max_position_notional_pct=risk["max_position_notional_pct"], allow_short=risk["allow_short"],
            max_liquidity_participation_pct=risk["max_liquidity_participation_pct"],
            trailing_enabled=risk["trailing_enabled"], breakeven_at_r=risk["breakeven_at_r"],
            trail_atr_mult=risk["trail_atr_mult"]),
        session=SessionConfig(
            no_entry_before=time.fromisoformat(sess["no_entry_before"]),
            no_entry_after=time.fromisoformat(sess["no_entry_after"]),
            square_off_at=time.fromisoformat(sess["square_off_at"]),
            max_holding_minutes=risk["max_holding_minutes"], min_holding_minutes=risk["min_holding_minutes"]),
        execution=ExecutionModel(
            slippage_bps=paper["slippage_bps"], assumed_spread_bps=paper["assumed_spread_bps"],
            latency_ms=paper["latency_ms"], max_volume_participation_pct=paper["max_volume_participation_pct"],
            limit_fill_requires_trade_through=True, brokerage_model=paper["brokerage_model"],
            brokerage_flat_per_order=paper["brokerage_flat_per_order"], brokerage_pct=paper["brokerage_pct"]),
        agents=AgentPolicy(
            news_unavailable_policy=a["news"]["params"]["unavailable_policy"],
            news_reduced_size_factor=a["news"]["params"]["reduced_size_factor"],
            news_lookback_hours=a["news"]["params"]["lookback_hours"],
            news_breaking_minutes=a["news"]["params"]["breaking_minutes"],
            news_high_impact_threshold=a["news"]["params"]["high_impact_threshold"],
            require_market_alignment=a["market"]["params"]["require_market_alignment"],
            max_bar_age_seconds=fresh["max_bar_age_seconds"], max_quote_age_seconds=fresh["max_quote_age_seconds"],
            max_wait_bars=a["decision"]["params"]["max_wait_bars"],
            min_atr_pct=a["volatility"]["params"]["min_atr_pct"], max_atr_pct=a["volatility"]["params"]["max_atr_pct"],
            max_spread_pct=risk["max_spread_pct"], min_avg_turnover_1m=risk["min_avg_turnover_1m"],
            max_relative_volume=a["volatility"]["params"]["max_relative_volume"],
            max_bar_move_atr=a["volatility"]["params"]["max_bar_move_atr"],
            abnormal_index_move_pct=a["market"]["params"]["abnormal_index_move_pct"],
            high_volatility_atr_pct=a["market"]["params"]["high_volatility_atr_pct"],
            abnormal_adverse_move_atr=a["monitoring"]["params"]["abnormal_adverse_move_atr"],
            disabled_agents=sorted(n for n, v in a.items() if not v["enabled"]),
            confidence_thresholds={n: v["confidence_threshold"] for n, v in a.items()
                                   if v.get("confidence_threshold") is not None}),
        watchlist=list(uni.value["symbols"]),
    )
    return ResolvedConfig(trading, st.code, st.strategy_type, st.version, params, agents, uni.name,
                          (uni.value or {}).get("filters", {}), paper, sources)


def snapshot(s, rc: ResolvedConfig, actor: str = "system", note: str | None = None) -> int:
    """Persist (or reuse) an immutable snapshot of the resolved configuration; returns its version."""
    body = rc.to_json()
    h = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    row = s.scalar(select(TradingConfigVersion).where(TradingConfigVersion.config_hash == h))
    if row is None:
        ver = (s.scalar(select(func.max(TradingConfigVersion.version))) or 0) + 1
        row = TradingConfigVersion(version=ver, config_hash=h, sources=rc.sources, config=body, is_active=False,
                                   change_note=note, created_by=actor)
        s.add(row)
        s.flush()
    rc.snapshot_version = row.version
    return row.version
