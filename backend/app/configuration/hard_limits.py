"""Non-configurable safety limits.

These are deliberately code constants, not database values: they bound what any configuration
(dashboard, API, rollback) can set. Changing them requires a code change and review.
"""
from __future__ import annotations

from datetime import time

LIVE_ORDER_PATH_AVAILABLE = False  # this release contains no live order code at all

HARD_LIMITS = {
    "risk_per_trade_pct_max": 1.0,
    "daily_loss_limit_pct_max": 3.0,
    "max_open_positions_max": 5,
    "max_trades_per_day_max": 30,
    "max_consecutive_losses_max": 5,
    "min_reward_risk_min": 1.0,
    "max_position_notional_pct_max": 100.0,   # no leverage
    "max_holding_minutes_max": 120,
    "max_liquidity_participation_pct_max": 20.0,
    "max_spread_pct_max": 0.5,
    "square_off_latest": time(15, 20),
    "entry_earliest": time(9, 15),
    "virtual_capital_max": 10_000_000.0,
    "virtual_capital_min": 10_000.0,
    "agent_timeout_seconds_max": 60.0,
    "agent_retries_max": 5,
    "max_bar_age_seconds_max": 300,
    "max_quote_age_seconds_max": 60,
}

MANDATORY_AGENTS = {"risk", "decision", "monitoring"}  # can never be disabled
DETERMINISTIC_AGENTS = {"risk", "decision", "monitoring", "volatility", "technical", "market"}
LLM_CAPABLE_AGENTS = {"news": "news summaries", "decision": "plain-language explanation of decisions (after the decision)"}
CONFIDENCE_AGENTS = {"market", "technical", "volatility"}


def hard_limit_violations(domain: str, value: dict) -> list[str]:
    """Return human-readable violations for a candidate configuration value."""
    H = HARD_LIMITS
    v: list[str] = []

    def over(field, limit, label=None):
        x = value.get(field)
        if x is not None and x > limit:
            v.append(f"{label or field} {x} exceeds hard limit {limit}")

    def under(field, limit, label=None):
        x = value.get(field)
        if x is not None and x < limit:
            v.append(f"{label or field} {x} is below hard limit {limit}")

    if domain == "risk":
        over("risk_per_trade_pct", H["risk_per_trade_pct_max"])
        over("daily_loss_limit_pct", H["daily_loss_limit_pct_max"])
        over("max_open_positions", H["max_open_positions_max"])
        over("max_trades_per_day", H["max_trades_per_day_max"])
        over("max_consecutive_losses", H["max_consecutive_losses_max"])
        under("min_reward_risk", H["min_reward_risk_min"])
        over("max_position_notional_pct", H["max_position_notional_pct_max"], "max stock exposure %")
        over("max_holding_minutes", H["max_holding_minutes_max"])
        over("max_liquidity_participation_pct", H["max_liquidity_participation_pct_max"])
        over("max_spread_pct", H["max_spread_pct_max"])
        if value.get("allow_overnight"):
            v.append("overnight positions are not allowed")
        if value.get("allow_leverage"):
            v.append("leverage is not allowed")
    elif domain == "system:session":
        sq = _t(value.get("square_off_at"))
        if sq and sq > H["square_off_latest"]:
            v.append(f"square_off_at {sq} is later than hard limit {H['square_off_latest']}")
        st = _t(value.get("no_entry_before"))
        if st and st < H["entry_earliest"]:
            v.append(f"no_entry_before {st} is earlier than market open {H['entry_earliest']}")
    elif domain == "system:data_freshness":
        over("max_bar_age_seconds", H["max_bar_age_seconds_max"])
        over("max_quote_age_seconds", H["max_quote_age_seconds_max"])
    elif domain == "trading_mode:paper":
        over("virtual_capital", H["virtual_capital_max"])
        under("virtual_capital", H["virtual_capital_min"])
    elif domain == "trading_mode:live":
        if value.get("enabled"):
            v.append("live trading cannot be enabled through configuration in this release")
    elif domain == "agent":
        over("timeout_seconds", H["agent_timeout_seconds_max"])
        over("max_retries", H["agent_retries_max"])
    return v


def _t(x):
    if x is None:
        return None
    if isinstance(x, time):
        return x
    return time.fromisoformat(str(x))
