"""Agent 1: Market Analysis. Deterministic rules over Nifty 50 (or a labelled universe proxy)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from app.agents.context import AgentContext
from app.agents.schemas import EvaluationRequest, MarketAnalysisOutput


def _day_change_pct(feats: pd.DataFrame, i: int) -> float | None:
    ts = feats.index[i]
    day = ts.tz_convert("Asia/Kolkata").date()
    window = feats.iloc[: i + 1]
    same = window[window.index.tz_convert("Asia/Kolkata").date == day]
    if same.empty:
        return None
    o = float(same["open"].iloc[0])
    return (float(feats["close"].iloc[i]) / o - 1) * 100 if o > 0 else None


def analyze_market(req: EvaluationRequest, ctx: AgentContext) -> MarketAnalysisOutput:
    pol = ctx.config.agents
    reasons: list[str] = []
    out = MarketAnalysisOutput()

    # --- breadth and sectors from the watchlist universe (as of the bar)
    rows = ctx.universe_rows(req.bar_ts)
    sector_moves: dict[str, list[float]] = {}
    adv = dec = above_vwap = n = 0
    day_changes = []
    for sym, r in rows.items():
        if sym == "NIFTY50" or r is None:
            continue
        do = r.get("day_open")
        if do is None or pd.isna(do) or do <= 0:
            continue
        ch = (float(r["close"]) / float(do) - 1) * 100
        day_changes.append(ch)
        n += 1
        adv += ch > 0
        dec += ch < 0
        if not pd.isna(r.get("vwap", np.nan)):
            above_vwap += float(r["close"]) > float(r["vwap"])
        sec = ctx.stock_meta(sym).sector or "UNKNOWN"
        sector_moves.setdefault(sec, []).append(ch)
    out.sector_strength = {k: round(float(np.mean(v)), 3) for k, v in sector_moves.items()}
    if n:
        out.breadth = {"advancers": adv, "decliners": dec, "universe": n,
                       "above_vwap_pct": round(above_vwap / n * 100, 1),
                       "advance_decline_ratio": round(adv / max(1, dec), 2)}

    # --- index direction
    idx = ctx.index_features(req.bar_ts)
    trend, regime, strength, conf = "UNKNOWN", "UNKNOWN", 0.0, 0.0
    if idx is not None:
        feats, i = idx
        r = feats.iloc[i]
        age = (req.decision_time - (feats.index[i] + pd.Timedelta(minutes=1)).to_pydatetime()).total_seconds()
        if age > pol.max_bar_age_seconds:
            reasons.append("INDEX_DATA_STALE")
        out.index_source = "index"
        chg = _day_change_pct(feats, i)
        out.nifty_change_pct = None if chg is None else round(chg, 3)
        t5 = r.get("trend_5m", "NONE")
        above = float(r["close"]) > float(r["vwap"]) if not pd.isna(r["vwap"]) else None
        ema_up = (r["ema_fast"] > r["ema_slow"]) if not pd.isna(r["ema_slow"]) else None
        votes = [t5 == "UP" and 1 or t5 == "DOWN" and -1 or 0,
                 1 if above else -1 if above is False else 0,
                 1 if ema_up else -1 if ema_up is False else 0,
                 int(np.sign(chg)) if chg is not None and abs(chg) > 0.1 else 0]
        score = sum(votes)
        trend = "BULLISH" if score >= 2 else "BEARISH" if score <= -2 else "SIDEWAYS"
        conf = 0.5 + 0.125 * abs(score)
        # abnormal: last completed 5 one-minute bars moved more than threshold
        lo = max(0, i - 4)
        move5 = abs(float(feats["close"].iloc[i]) / float(feats["open"].iloc[lo]) - 1) * 100
        atr_pct = r.get("atr_pct", np.nan)
        if move5 >= pol.abnormal_index_move_pct:
            regime = "ABNORMAL"
            reasons.append(f"ABNORMAL_INDEX_MOVE_{move5:.2f}PCT_5M")
        elif not pd.isna(atr_pct) and atr_pct > pol.high_volatility_atr_pct:
            regime = "HIGH_VOLATILITY"
        else:
            regime = {"BULLISH": "TRENDING_UP", "BEARISH": "TRENDING_DOWN"}.get(trend, "RANGE")
        strength = float(min(1.0, abs(chg or 0) / 1.0 * 0.5 + abs(score) / 4 * 0.5))
    elif day_changes:
        out.index_source = "universe_proxy"
        med = float(np.median(day_changes))
        ad = out.breadth.get("advance_decline_ratio", 1.0)
        trend = "BULLISH" if med > 0.15 and ad >= 1.5 else "BEARISH" if med < -0.15 and ad <= 0.67 else "SIDEWAYS"
        regime = {"BULLISH": "TRENDING_UP", "BEARISH": "TRENDING_DOWN"}.get(trend, "RANGE")
        strength = float(min(1.0, abs(med)))
        conf = 0.4  # proxy, lower confidence
        if max(abs(x) for x in day_changes) > 8:
            regime = "ABNORMAL"
            reasons.append("ABNORMAL_UNIVERSE_MOVE")
    else:
        reasons.append("NO_MARKET_DATA")

    out.market_trend, out.market_regime = trend, regime
    out.market_strength = round(strength, 3)
    out.market_confidence = round(conf, 3)
    out.rejection_reasons = reasons
    out.trading_allowed = not reasons and regime not in ("ABNORMAL", "UNKNOWN")
    if regime == "UNKNOWN" and "NO_MARKET_DATA" not in reasons:
        out.rejection_reasons.append("MARKET_REGIME_UNKNOWN")
    return out
