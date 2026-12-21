"""Strategy types available in code. Strategy *instances* (code, params, versions, enabled state)
live in the database; users can create named instances of any type from the dashboard."""
from __future__ import annotations

from app.strategies.base import Strategy
from app.strategies.ema_trend import EmaTrendStrategy
from app.strategies.opening_range_breakout import OpeningRangeBreakoutStrategy
from app.strategies.vwap_pullback import VwapPullbackStrategy

STRATEGY_TYPES: dict[str, type[Strategy]] = {
    "VWAP_PULLBACK": VwapPullbackStrategy,
    "ORB": OpeningRangeBreakoutStrategy,
    "EMA_TREND": EmaTrendStrategy,
}
STRATEGIES = STRATEGY_TYPES  # backwards-compatible name


def strategy_class(strategy_type: str) -> type[Strategy]:
    if strategy_type not in STRATEGY_TYPES:
        raise KeyError(f"unknown strategy type {strategy_type}")
    return STRATEGY_TYPES[strategy_type]


def default_params(strategy_type: str) -> dict:
    return strategy_class(strategy_type).params_model().model_dump(mode="json")


def build_strategy(strategy_type: str, params: dict | None = None, version: int = 1, code: str | None = None) -> Strategy:
    return strategy_class(strategy_type)(params, version, code)


def validate_params(strategy_type: str, params: dict) -> dict:
    return strategy_class(strategy_type).params_model(**params).model_dump(mode="json")


def params_schema(strategy_type: str) -> dict:
    return strategy_class(strategy_type).params_model.model_json_schema()


def type_catalogue() -> list[dict]:
    return [{"type": k, "label": c.label, "description": c.description, "experimental": c.experimental,
             "required_agents": sorted(c.required_agents), "params_schema": c.params_model.model_json_schema(),
             "defaults": default_params(k)} for k, c in STRATEGY_TYPES.items()]
