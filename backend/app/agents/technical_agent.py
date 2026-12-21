"""Agent 2: Technical Analysis. Wraps the deterministic strategy evaluation and adds context."""
from __future__ import annotations

import pandas as pd

from app.agents.context import AgentContext
from app.agents.schemas import EvaluationRequest, Side, TechnicalAnalysisOutput
from app.indicators import swing_levels


def analyze_technical(req: EvaluationRequest, ctx: AgentContext) -> TechnicalAnalysisOutput:
    out = TechnicalAnalysisOutput(stock_symbol=req.symbol)
    got = ctx.features(req.symbol, req.bar_ts)
    if got is None:
        out.rejection_reasons = ["NO_MARKET_DATA"]
        return out
    feats, i = got
    if feats.index[i] != pd.Timestamp(req.bar_ts):
        out.rejection_reasons = ["SIGNAL_BAR_NOT_FOUND"]
        return out
    meta = ctx.stock_meta(req.symbol)
    ev = ctx.strategy.evaluate_row(req.symbol, feats, i, meta.tick_size,
                                   allow_short=ctx.config.risk.allow_short and meta.shortable)
    out.indicators = ev.features
    out.atr = ev.atr
    out.trend_5m = str(ev.features.get("trend_5m", "NONE"))
    conds = ev.long_conditions if req.side_hint == Side.LONG else ev.short_conditions
    out.conditions = [c.to_dict() for c in conds]
    out.technical_confidence = round(sum(c.passed for c in conds) / max(1, len(conds)), 3)

    r = feats.iloc[i]
    rsi_v = r.get("rsi")
    atr_v = r.get("atr")
    if not pd.isna(rsi_v) and not pd.isna(atr_v) and atr_v > 0:
        m_rsi = (float(rsi_v) - 50) / 50
        m_ema = max(-1.0, min(1.0, (float(r["close"]) - float(r["ema_fast"])) / float(atr_v)))
        out.momentum_score = round(0.5 * m_rsi + 0.5 * m_ema, 3)
    sup, res = swing_levels(feats.iloc[: i + 1], lookback=60)
    out.support, out.resistance = sup, res

    if ev.side is None:
        out.signal = Side.NONE
        out.rejection_reasons = ev.failed or ["NO_SIGNAL"]
        return out
    if ev.side != str(req.side_hint):
        out.signal = Side(ev.side)
        out.rejection_reasons = ["SIGNAL_SIDE_MISMATCH"]
        return out
    out.signal = Side(ev.side)
    out.entry_price, out.stop_loss, out.target_price = ev.entry_ref, ev.stop, ev.target
    out.trend_confirmation = (ev.side == "LONG" and out.trend_5m == "UP") or (ev.side == "SHORT" and out.trend_5m == "DOWN")
    return out
