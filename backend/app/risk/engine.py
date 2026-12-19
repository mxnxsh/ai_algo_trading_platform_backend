"""Deterministic risk engine. No LLM involvement. Every rejection carries a machine-readable code."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime

from app.core.clock import to_ist
from app.core.trading_config import ExecutionModel, RiskLimits, SessionConfig
from app.risk.charges import BrokerageModel, ChargeScheduleMissing, leg_charges

MIN_RISK_FRACTION = 0.25  # a trade must risk at least 25% of the normal per-trade budget


@dataclass
class TradeProposal:
    symbol: str
    side: str                  # LONG | SHORT
    entry_price: float         # expected fill (includes spread + slippage)
    stop_loss: float
    target_price: float
    signal_key: str
    decision_time: datetime
    tick_size: float = 0.05
    shortable: bool = True
    avg_volume_1m: float | None = None
    size_factor: float = 1.0   # e.g. reduced size under news-unavailable policy


@dataclass
class AccountState:
    equity_start_of_day: float
    available_cash: float
    open_positions: list[str] = field(default_factory=list)  # symbols
    open_risk: float = 0.0                 # sum of worst-case loss of open positions
    trades_today: int = 0                  # entries taken today
    realized_pnl_today: float = 0.0        # net of charges
    consecutive_losses: int = 0
    kill_switch: bool = False
    paused: bool = False
    seen_signal_keys: set[str] = field(default_factory=set)


@dataclass
class RiskResult:
    approved: bool
    position_size: int
    risk_amount: float
    entry_price: float
    stop_loss: float
    target_price: float
    reward_risk_ratio: float | None
    gross_reward_risk: float | None
    est_charges_stop: float
    est_charges_target: float
    daily_risk_remaining: float
    max_risk_per_trade: float
    rejection_reasons: list[str]
    notes: list[str] = field(default_factory=list)


class RiskEngine:
    def __init__(self, limits: RiskLimits, session: SessionConfig, execution: ExecutionModel):
        self.limits = limits
        self.session = session
        self.brokerage = BrokerageModel(execution.brokerage_model, execution.brokerage_flat_per_order,
                                        execution.brokerage_pct)

    def _charges(self, side: str, entry: float, exit_: float, qty: int, d: date) -> float:
        legs = ("BUY", "SELL") if side == "LONG" else ("SELL", "BUY")
        return (leg_charges(legs[0], entry, qty, d, self.brokerage).total
                + leg_charges(legs[1], exit_, qty, d, self.brokerage).total)

    def evaluate(self, p: TradeProposal, a: AccountState) -> RiskResult:
        L = self.limits
        reasons: list[str] = []
        notes: list[str] = []
        base = min(L.virtual_capital, a.equity_start_of_day) if a.equity_start_of_day > 0 else 0.0
        max_risk = base * L.risk_per_trade_pct / 100 * max(0.0, min(1.0, p.size_factor))
        daily_limit = base * L.daily_loss_limit_pct / 100
        daily_remaining = daily_limit + min(0.0, a.realized_pnl_today) - a.open_risk
        ist = to_ist(p.decision_time)
        trade_date = ist.date()

        def result(approved=False, qty=0, risk=0.0, rr=None, grr=None, cs=0.0, ct=0.0):
            return RiskResult(approved, qty, round(risk, 2), p.entry_price, p.stop_loss, p.target_price,
                              None if rr is None else round(rr, 3), None if grr is None else round(grr, 3),
                              round(cs, 2), round(ct, 2), round(daily_remaining, 2), round(max_risk, 2),
                              reasons, notes)

        # --- hard account/state gates
        if a.kill_switch:
            reasons.append("KILL_SWITCH_ACTIVE")
        if a.paused:
            reasons.append("TRADING_PAUSED")
        if p.signal_key in a.seen_signal_keys:
            reasons.append("DUPLICATE_SIGNAL")
        if p.symbol in a.open_positions:
            reasons.append("POSITION_ALREADY_OPEN_IN_SYMBOL")
        if len(a.open_positions) >= L.max_open_positions:
            reasons.append("MAX_OPEN_POSITIONS")
        if a.trades_today >= L.max_trades_per_day:
            reasons.append("MAX_TRADES_PER_DAY")
        if a.consecutive_losses >= L.max_consecutive_losses:
            reasons.append("CONSECUTIVE_LOSS_PAUSE")
        if a.realized_pnl_today <= -daily_limit:
            reasons.append("DAILY_LOSS_LIMIT_REACHED")
        if not (self.session.no_entry_before <= ist.time() <= self.session.no_entry_after):
            reasons.append("OUTSIDE_ENTRY_WINDOW")
        if p.side == "SHORT" and not (L.allow_short and p.shortable):
            reasons.append("SHORT_NOT_ALLOWED")
        if p.side not in ("LONG", "SHORT"):
            reasons.append("INVALID_SIDE")

        # --- price sanity
        valid_levels = (p.stop_loss < p.entry_price < p.target_price) if p.side == "LONG" else \
            (p.target_price < p.entry_price < p.stop_loss)
        if not valid_levels:
            reasons.append("INVALID_STOP_TARGET_LEVELS")
        per_share = abs(p.entry_price - p.stop_loss)
        if per_share < 2 * p.tick_size:
            reasons.append("STOP_TOO_TIGHT")
        if any(math.isnan(x) or x <= 0 for x in (p.entry_price, p.stop_loss, p.target_price)):
            reasons.append("INVALID_PRICE")
        if reasons:
            return result()

        # --- sizing (deterministic)
        try:
            self._charges(p.side, p.entry_price, p.stop_loss, 1, trade_date)
        except ChargeScheduleMissing as e:
            reasons.append("CHARGE_SCHEDULE_MISSING")
            notes.append(str(e))
            return result()

        qty_risk = int(max_risk // per_share)
        qty_cash = int((a.available_cash * L.max_position_notional_pct / 100) // p.entry_price)
        qty_liq = (int(p.avg_volume_1m * L.max_liquidity_participation_pct / 100)
                   if p.avg_volume_1m is not None else None)
        caps = {"risk": qty_risk, "cash": qty_cash}
        if qty_liq is not None:
            caps["liquidity"] = qty_liq
        else:
            notes.append("no volume data: liquidity cap not applied")
        qty = min(caps.values())
        binding = min(caps, key=caps.get)
        # include stop-out charges in the per-trade and daily risk budgets
        budget = min(max_risk, daily_remaining)
        while qty > 0 and per_share * qty + self._charges(p.side, p.entry_price, p.stop_loss, qty, trade_date) > budget:
            qty -= max(1, qty // 50)
        if qty < 1:
            if daily_remaining < max_risk:
                reasons.append("DAILY_RISK_BUDGET_EXHAUSTED")
            elif binding == "cash":
                reasons.append("INSUFFICIENT_CAPITAL")
            elif binding == "liquidity":
                reasons.append("INSUFFICIENT_LIQUIDITY")
            else:
                reasons.append("POSITION_SIZE_ZERO")
            return result()

        cs = self._charges(p.side, p.entry_price, p.stop_loss, qty, trade_date)
        # token positions (e.g. 1 share because the daily budget is almost used) are rejected
        if per_share * qty + cs < MIN_RISK_FRACTION * max_risk:
            reasons.append("DAILY_RISK_BUDGET_EXHAUSTED" if budget < max_risk else "POSITION_TOO_SMALL")
            return result()
        ct = self._charges(p.side, p.entry_price, p.target_price, qty, trade_date)
        reward_ps = abs(p.target_price - p.entry_price)
        gross_rr = reward_ps / per_share
        net_reward = reward_ps * qty - ct
        net_risk = per_share * qty + cs
        rr = net_reward / net_risk if net_risk > 0 else 0.0
        notes.append(f"size capped by {binding}; caps={caps}")
        if rr < L.min_reward_risk:
            reasons.append("REWARD_RISK_BELOW_MIN_AFTER_COSTS")
            return result(False, qty, net_risk, rr, gross_rr, cs, ct)
        return result(True, qty, net_risk, rr, gross_rr, cs, ct)
