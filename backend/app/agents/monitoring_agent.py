"""Agent 7: Trade Monitoring. Deterministic exit logic for open paper positions.

Stops and targets are resting orders in the PaperBroker (they fill on price, like exchange
orders). This agent handles everything else: EOD square-off, time stop, opposite signal,
abnormal adverse move, and trailing-stop updates (only ever tightening).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.agents.schemas import MonitoringOutput
from app.core.clock import to_ist
from app.core.trading_config import TradingConfig
from app.strategies.base import round_tick


@dataclass
class PositionView:
    position_id: int | str
    symbol: str
    side: str                 # LONG | SHORT
    quantity: int
    entry_price: float
    initial_stop: float
    stop_loss: float
    target_price: float
    opened_at: datetime
    max_favorable_price: float
    tick_size: float = 0.05


@dataclass
class BarView:
    ts: datetime              # bar close time (or tick time)
    open: float
    high: float
    low: float
    close: float
    atr: float | None
    opposite_signal: bool = False


def monitor_position(pos: PositionView, bar: BarView, now: datetime, cfg: TradingConfig,
                     strategy_params: dict) -> MonitoringOutput:
    out = MonitoringOutput(position_id=pos.position_id, symbol=pos.symbol, last_price=bar.close)
    sign = 1 if pos.side == "LONG" else -1
    out.unrealized_pnl = round((bar.close - pos.entry_price) * sign * pos.quantity, 2)
    held = (now - pos.opened_at).total_seconds() / 60
    out.holding_minutes = round(held, 2)
    r_ps = abs(pos.entry_price - pos.initial_stop)
    out.r_multiple = round((bar.close - pos.entry_price) * sign / r_ps, 3) if r_ps > 0 else None

    if to_ist(now).time() >= cfg.session.square_off_at:
        out.action, out.reason = "EXIT", "EOD_SQUARE_OFF"
        return out
    if held >= cfg.session.max_holding_minutes:
        out.action, out.reason = "EXIT", "TIME_STOP"
        return out
    if bar.atr and bar.atr > 0:
        adverse = (bar.open - bar.low) if pos.side == "LONG" else (bar.high - bar.open)
        if adverse > cfg.agents.abnormal_adverse_move_atr * bar.atr:
            out.action, out.reason = "EXIT", "ABNORMAL_ADVERSE_MOVE"
            return out
    if bar.opposite_signal and strategy_params.get("exit_on_opposite_signal", True) \
            and held >= cfg.session.min_holding_minutes:
        out.action, out.reason = "EXIT", "OPPOSITE_SIGNAL"
        return out

    trailing = cfg.risk.trailing_enabled and strategy_params.get("use_trailing_stop", True)
    if trailing and r_ps > 0 and bar.atr:
        fav = (pos.max_favorable_price - pos.entry_price) * sign
        if fav >= cfg.risk.breakeven_at_r * r_ps:
            trail = pos.max_favorable_price - sign * cfg.risk.trail_atr_mult * bar.atr
            be = pos.entry_price
            cand = max(be, trail) if pos.side == "LONG" else min(be, trail)
            cand = round_tick(cand, pos.tick_size, "down" if pos.side == "LONG" else "up")
            tighter = cand > pos.stop_loss if pos.side == "LONG" else cand < pos.stop_loss
            valid = cand < bar.close if pos.side == "LONG" else cand > bar.close
            if tighter and valid:
                out.action, out.reason, out.new_stop = "MODIFY_STOP", "TRAILING_STOP", cand
                return out
    out.reason = "HOLD"
    return out
