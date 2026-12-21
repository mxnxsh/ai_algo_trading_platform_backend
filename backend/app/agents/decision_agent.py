"""Agent 6: Final Trade Decision. Deterministic hard rules. Confidence is informational only.

Variants (backtest comparisons): A = technical + risk, B = + market, C = + market + news,
D = all agents. Paper trading always runs D. Risk, freshness, duplicate and position-limit
checks apply in every variant.
"""
from __future__ import annotations

from app.agents.context import AgentContext
from app.agents.schemas import (
    Decision,
    DecisionCheck,
    EvaluationRequest,
    FinalDecisionOutput,
    MarketAnalysisOutput,
    NewsIntelligenceOutput,
    RiskManagementOutput,
    Side,
    TechnicalAnalysisOutput,
    VolatilityLiquidityOutput,
)

VARIANT_AGENTS = {"A": set(), "B": {"market"}, "C": {"market", "news"}, "D": {"market", "news", "volatility"}}
LIMIT_CODES = {"MAX_OPEN_POSITIONS", "MAX_TRADES_PER_DAY", "POSITION_ALREADY_OPEN_IN_SYMBOL",
               "CONSECUTIVE_LOSS_PAUSE", "DAILY_LOSS_LIMIT_REACHED", "DAILY_RISK_BUDGET_EXHAUSTED"}


def _agent_failed(o) -> str | None:
    if o is None:
        return "agent output missing"
    if not o.ok:
        return f"agent {o.status}: {o.error or ''}".strip()
    return None


def decide(req: EvaluationRequest, ctx: AgentContext, *, duplicate: bool,
           market: MarketAnalysisOutput | None, technical: TechnicalAnalysisOutput | None,
           news: NewsIntelligenceOutput | None, volatility: VolatilityLiquidityOutput | None,
           risk: RiskManagementOutput | None) -> FinalDecisionOutput:
    pol = ctx.config.agents
    disabled = set(pol.disabled_agents)
    used = VARIANT_AGENTS.get(req.variant, VARIANT_AGENTS["D"]) - disabled
    checks: list[DecisionCheck] = []

    def add(name, passed, detail="", transient=False):
        checks.append(DecisionCheck(name=name, passed=bool(passed), detail=detail, transient=transient))

    # Optional agents switched off in configuration are listed explicitly, never silently dropped.
    for agent, check in (("market", "market_suitable"), ("news", "news_risk"), ("volatility", "liquidity")):
        if agent in disabled and agent in VARIANT_AGENTS.get(req.variant, VARIANT_AGENTS["D"]):
            checks.append(DecisionCheck(name=check, passed=True, skipped=True,
                                        detail=f"{agent} agent disabled by configuration (optional for this strategy)"))

    add("not_duplicate", not duplicate, "signal key already processed" if duplicate else "")

    if "market" in used:
        f = _agent_failed(market)
        if f:
            add("market_suitable", False, f)
            add("market_alignment", False, "market agent unavailable")
        else:
            add("market_suitable", market.trading_allowed, ",".join(market.rejection_reasons) or market.market_regime)
            if pol.require_market_alignment:
                against = (req.side_hint == Side.LONG and market.market_trend == "BEARISH") or \
                          (req.side_hint == Side.SHORT and market.market_trend == "BULLISH")
                add("market_alignment", not against, f"market {market.market_trend}, signal {req.side_hint}")

    f = _agent_failed(technical)
    if f:
        add("technical_signal", False, f)
    else:
        add("technical_signal", technical.signal != Side.NONE and technical.signal == req.side_hint
            and not technical.rejection_reasons, ",".join(technical.rejection_reasons) or str(technical.signal))

    if "news" in used:
        f = _agent_failed(news)
        if f:
            add("news_risk", False, f)
        else:
            add("news_risk", news.recommendation in ("ALLOW", "ALLOW_REDUCED"),
                f"{news.provider_status}/{news.trading_risk}/{news.recommendation}"
                + (f" policy={news.policy_applied}" if news.policy_applied else ""))

    if "volatility" in used:
        f = _agent_failed(volatility)
        if f:
            add("liquidity", False, f)
        else:
            only_spread = volatility.rejection_reasons == ["SPREAD_WIDE"]
            add("liquidity", volatility.market_suitable, ",".join(volatility.rejection_reasons) or
                volatility.volatility_level, transient=only_spread)

    age = (req.decision_time - req.bar_close_ts).total_seconds()
    add("data_fresh", age <= pol.max_bar_age_seconds, f"bar age {age:.0f}s (max {pol.max_bar_age_seconds}s)",
        transient=True)

    f = _agent_failed(risk)
    if f:
        add("risk_approved", False, f)
        add("reward_risk", False, "risk agent unavailable")
        add("position_limits", False, "risk agent unavailable")
    else:
        add("risk_approved", risk.approved, ",".join(risk.rejection_reasons) or f"qty={risk.position_size}")
        rr = risk.reward_risk_ratio
        add("reward_risk", rr is not None and rr >= ctx.config.risk.min_reward_risk,
            f"net R:R {rr} (min {ctx.config.risk.min_reward_risk})")
        hit = sorted(LIMIT_CODES.intersection(risk.rejection_reasons))
        acct = ctx.account_state()
        over = len(acct.open_positions) >= ctx.config.risk.max_open_positions or \
            acct.trades_today >= ctx.config.risk.max_trades_per_day
        add("position_limits", not hit and not over, ",".join(hit) or ("limit reached" if over else "within limits"))

    # Confidence thresholds can only TIGHTEN the decision (an extra failing check), never loosen it.
    for agent_name, out in (("market", market), ("technical", technical), ("volatility", volatility)):
        thr = pol.confidence_thresholds.get(agent_name)
        if thr is None or out is None or not out.ok or agent_name in disabled:
            continue
        conf = out.summary_confidence()
        add(f"{agent_name}_confidence", conf is not None and conf >= thr, f"confidence {conf} (threshold {thr})")

    failed = [c for c in checks if not c.passed]
    if not failed:
        decision = Decision.APPROVE
    elif all(c.transient for c in failed) and req.attempt <= pol.max_wait_bars:
        decision = Decision.WAIT
    else:
        decision = Decision.REJECT

    confs = [x.summary_confidence() for x in (market, technical, volatility) if x is not None and x.ok]
    confs = [c for c in confs if c is not None]
    conf = round(sum(confs) / len(confs), 3) if confs else 0.0
    if decision == Decision.APPROVE:
        summary = (f"APPROVE {req.side_hint} {req.symbol}: all {len(checks)} checks passed; "
                   f"qty {risk.position_size}, entry~{risk.entry_price}, SL {risk.stop_loss}, "
                   f"TGT {risk.target_price}, net R:R {risk.reward_risk_ratio}.")
    else:
        summary = f"{decision} {req.side_hint} {req.symbol}: failed " + "; ".join(
            f"{c.name} ({c.detail})" for c in failed)
    return FinalDecisionOutput(decision=decision, checks=checks, failed_checks=[c.name for c in failed],
                               confidence_score=conf, reasoning_summary=summary[:2000],
                               rejection_reasons=[c.name for c in failed])
