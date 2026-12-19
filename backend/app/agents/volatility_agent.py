"""Agent 4: Volatility and Liquidity."""
from __future__ import annotations

import pandas as pd

from app.agents.context import AgentContext
from app.agents.schemas import EvaluationRequest, VolatilityLiquidityOutput

REFERENCE_TURNOVER_1M = 1_000_000.0  # Rs per minute considered fully liquid for our order sizes


def analyze_volatility(req: EvaluationRequest, ctx: AgentContext) -> VolatilityLiquidityOutput:
    pol = ctx.config.agents
    out = VolatilityLiquidityOutput()
    reasons: list[str] = []
    got = ctx.features(req.symbol, req.bar_ts)
    if got is None:
        out.rejection_reasons = ["NO_MARKET_DATA"]
        return out
    feats, i = got
    r = feats.iloc[i]
    win = feats.iloc[max(0, i - 19): i + 1]
    atr_pct = None if pd.isna(r.get("atr_pct")) else float(r["atr_pct"])
    out.atr_pct = None if atr_pct is None else round(atr_pct, 4)
    if atr_pct is None:
        out.volatility_level = "UNKNOWN"
        reasons.append("ATR_UNAVAILABLE")
    elif atr_pct < pol.min_atr_pct:
        out.volatility_level = "LOW"
        reasons.append("VOLATILITY_TOO_LOW_FOR_COSTS")
    elif atr_pct > pol.max_atr_pct:
        out.volatility_level = "EXTREME"
        reasons.append("VOLATILITY_TOO_HIGH")
    else:
        out.volatility_level = "HIGH" if atr_pct > (pol.min_atr_pct + pol.max_atr_pct) / 2 else "NORMAL"

    avg_vol = float(win["volume"].mean()) if len(win) else 0.0
    turnover = float((win["volume"] * win["close"]).mean()) if len(win) else 0.0
    out.avg_volume_1m, out.avg_turnover_1m = round(avg_vol, 1), round(turnover, 1)
    out.liquidity_score = round(min(1.0, turnover / REFERENCE_TURNOVER_1M), 3)
    if out.liquidity_score < 0.2:
        reasons.append("LOW_LIQUIDITY")
    rel = r.get("rel_volume")
    out.relative_volume = None if pd.isna(rel) else round(float(rel), 3)
    if out.relative_volume is not None and out.relative_volume > pol.max_relative_volume:
        reasons.append("ABNORMAL_VOLUME_SPIKE")
    atr_v = r.get("atr14")
    if not pd.isna(atr_v) and atr_v > 0:
        move = abs(float(r["close"]) - float(r["open"])) / float(atr_v)
        if move > pol.max_bar_move_atr:
            reasons.append("SUDDEN_PRICE_MOVE")

    # spread: a real quote is required in paper mode; assumed spread only in backtests
    q = ctx.quote(req.symbol)
    if q is not None and q.spread_pct is not None:
        age = (req.decision_time - q.ts).total_seconds()
        out.quote_age_seconds = round(age, 2)
        out.spread_percentage = round(q.spread_pct, 4)
        out.spread_source = "quote"
        if age > pol.max_quote_age_seconds:
            reasons.append("QUOTE_STALE")
    elif req.mode in ("backtest", "replay"):  # simulated sessions only; never live paper
        out.spread_percentage = ctx.config.execution.assumed_spread_bps / 100
        out.spread_source = "assumed"
    else:
        reasons.append("NO_QUOTE_FOR_SPREAD")
    if out.spread_percentage is not None and out.spread_percentage > pol.max_spread_pct:
        reasons.append("SPREAD_WIDE")

    hard = [x for x in reasons if x not in ("SPREAD_WIDE",)]
    out.execution_risk = "HIGH" if hard else "MEDIUM" if reasons or out.liquidity_score < 0.5 else "LOW"
    out.market_suitable = not reasons
    out.rejection_reasons = reasons
    return out
