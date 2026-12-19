"""Per-day risk state (entries, realised P&L, loss streak) feeding the risk engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from app.execution.paper_broker import PaperBroker
from app.risk.engine import AccountState


@dataclass
class DayStats:
    day: date
    equity_start: float
    entries: int = 0
    closed: int = 0
    wins: int = 0
    losses: int = 0
    realized_net: float = 0.0
    gross: float = 0.0
    charges: float = 0.0
    consecutive_losses: int = 0
    peak_equity: float = 0.0
    max_drawdown_pct: float = 0.0
    signal_keys: set[str] = field(default_factory=set)


class DailyRiskTracker:
    def __init__(self, broker: PaperBroker):
        self.broker = broker
        self.day: DayStats | None = None
        self.history: list[DayStats] = []
        self.paused_reason: str | None = None
        self.manual_pause = False

    def roll(self, d: date) -> DayStats:
        if self.day is None or self.day.day != d:
            if self.day is not None:
                self.history.append(self.day)
            eq = self.broker.equity()
            self.day = DayStats(d, eq, peak_equity=eq)
            self.paused_reason = None
        return self.day

    def on_entry(self, signal_key: str | None) -> None:
        if self.day:
            self.day.entries += 1
            if signal_key:
                self.day.signal_keys.add(signal_key)

    def on_trade_closed(self, gross: float, charges: float) -> None:
        if not self.day:
            return
        net = gross - charges
        d = self.day
        d.closed += 1
        d.gross += gross
        d.charges += charges
        d.realized_net += net
        if net > 0:
            d.wins += 1
            d.consecutive_losses = 0
        else:
            d.losses += 1
            d.consecutive_losses += 1

    def mark_equity(self) -> None:
        if not self.day:
            return
        eq = self.broker.equity()
        self.day.peak_equity = max(self.day.peak_equity, eq)
        if self.day.peak_equity > 0:
            dd = (self.day.peak_equity - eq) / self.day.peak_equity * 100
            self.day.max_drawdown_pct = max(self.day.max_drawdown_pct, dd)

    def open_risk(self) -> float:
        tot = 0.0
        for p in self.broker.open_positions():
            sign = 1 if p.side == "LONG" else -1
            tot += max(0.0, (p.avg_entry_price - p.stop_loss) * sign * p.open_quantity)
        return tot

    def account_state(self, kill_switch: bool = False) -> AccountState:
        from app.execution.interfaces import OrderPurpose

        d = self.day
        syms = [p.symbol for p in self.broker.open_positions()]
        # pending entry orders count as positions so simultaneous approvals cannot exceed the limit
        syms += [o.symbol for o in self.broker.active_orders() if o.purpose == OrderPurpose.ENTRY and o.symbol not in syms]
        return AccountState(
            equity_start_of_day=d.equity_start if d else self.broker.equity(),
            available_cash=self.broker.available_cash(),
            open_positions=syms,
            open_risk=self.open_risk(),
            trades_today=d.entries if d else 0,
            realized_pnl_today=d.realized_net if d else 0.0,
            consecutive_losses=d.consecutive_losses if d else 0,
            kill_switch=kill_switch or self.broker.kill_switch,
            paused=self.manual_pause,
            seen_signal_keys=set(d.signal_keys) if d else set(),
        )
