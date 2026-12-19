from __future__ import annotations

from app.strategies.base import Strategy
from app.strategies.opening_range_breakout import OpeningRangeBreakoutStrategy, OrbParams
from app.strategies.vwap_pullback import VwapPullbackParams, VwapPullbackStrategy

STRATEGIES: dict[str, type[Strategy]] = {
    "VWAP_PULLBACK": VwapPullbackStrategy,
    "ORB": OpeningRangeBreakoutStrategy,
}
PARAMS = {"VWAP_PULLBACK": VwapPullbackParams, "ORB": OrbParams}


def default_params(code: str) -> dict:
    return PARAMS[code]().model_dump()


def build_strategy(code: str, params: dict | None = None, version: int = 1) -> Strategy:
    if code not in STRATEGIES:
        raise KeyError(f"unknown strategy {code}")
    return STRATEGIES[code](params, version)


def validate_params(code: str, params: dict) -> dict:
    return PARAMS[code](**params).model_dump()
