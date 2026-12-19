"""Agent 3: News Intelligence. Acts as a trading FILTER, never as an independent signal.

Freshness is computed from publication time (not ingestion time). Only articles published at or
before the decision time are considered, so backtests cannot see future news.
"""
from __future__ import annotations

from app.agents.context import AgentContext
from app.agents.schemas import EvaluationRequest, NewsIntelligenceOutput, NewsItemAssessment, Side

_RISK_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
ALWAYS_EVENT_RISK = {"earnings", "mergers_acquisitions", "regulatory", "litigation", "management_change"}


def _adverse(sentiment: str, side: Side) -> bool:
    return (side == Side.LONG and sentiment == "negative") or (side == Side.SHORT and sentiment == "positive")


def assess_item(rec, side: Side, now, pol) -> NewsItemAssessment:
    age_min = max(0.0, (now - rec.published_at).total_seconds() / 60)
    fresh = "BREAKING" if age_min <= pol.news_breaking_minutes else "RECENT" if age_min <= 24 * 60 else "STALE"
    hi = rec.impact_score >= pol.news_high_impact_threshold
    adverse = _adverse(rec.sentiment, side)
    risk = "LOW"
    if fresh == "BREAKING" and (hi or rec.event_category in ALWAYS_EVENT_RISK):
        risk = "HIGH"           # unexpected event: volatility risk regardless of direction
    elif fresh != "STALE" and hi and adverse:
        risk = "HIGH"
    elif fresh != "STALE" and adverse and rec.impact_score >= 0.4:
        risk = "MEDIUM"
    elif fresh == "STALE" and hi and adverse:
        risk = "MEDIUM"
    return NewsItemAssessment(
        stock_symbol=rec.symbol, news_headline=rec.headline, sentiment=rec.sentiment,
        sentiment_confidence=rec.sentiment_confidence, sentiment_model=rec.sentiment_model,
        event_category=rec.event_category, impact_score=rec.impact_score,
        publication_timestamp=rec.published_at, ingested_at=rec.ingested_at, news_freshness=fresh,
        age_minutes=round(age_min, 1), trading_risk=risk, recommendation="AVOID" if risk == "HIGH" else "ALLOW",
        source_url=rec.source_url, source_name=rec.source_name, is_mock=rec.is_mock, summary=rec.summary)


def analyze_news(req: EvaluationRequest, ctx: AgentContext) -> NewsIntelligenceOutput:
    pol = ctx.config.agents
    out = NewsIntelligenceOutput(stock_symbol=req.symbol)
    res = ctx.news(req.symbol, req.decision_time, pol.news_lookback_hours)
    out.provider_status = res.provider_status
    recs = [r for r in res.records if r.published_at <= req.decision_time]  # no future news
    items = [assess_item(r, req.side_hint, req.decision_time, pol) for r in recs]
    items.sort(key=lambda x: (_RISK_ORDER[x.trading_risk], x.impact_score), reverse=True)
    out.items = items[:20]
    out.headline_count = len(items)
    known_risk = max((_RISK_ORDER[x.trading_risk] for x in items), default=0)
    risk = {0: "LOW", 1: "MEDIUM", 2: "HIGH"}[known_risk]

    if res.provider_status == "UNAVAILABLE":
        # never silently ignore: known high-impact events from before the outage still block
        if risk == "HIGH":
            out.trading_risk, out.recommendation = "HIGH", "REJECT"
            out.rejection_reasons = ["HIGH_IMPACT_NEWS_EVENT", "NEWS_PROVIDER_UNAVAILABLE"]
            return out
        out.trading_risk = "UNKNOWN"
        out.policy_applied = pol.news_unavailable_policy
        if pol.news_unavailable_policy == "reject":
            out.recommendation = "REJECT"
            out.rejection_reasons = ["NEWS_PROVIDER_UNAVAILABLE"]
        elif pol.news_unavailable_policy == "allow_reduced_size":
            out.recommendation, out.size_factor = "ALLOW_REDUCED", pol.news_reduced_size_factor
        else:
            out.recommendation = "ALLOW"
        return out

    out.trading_risk = risk
    if risk == "HIGH":
        out.recommendation = "REJECT"
        out.rejection_reasons = ["HIGH_IMPACT_NEWS_EVENT"]
    else:
        out.recommendation = "ALLOW"
    return out
