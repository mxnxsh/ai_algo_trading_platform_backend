"""PaperBroker: a complete simulated broker. It never talks to a real broker.

Conservative execution rules
- Orders become eligible only after `latency_ms`.
- Market orders cross the spread (buy at ask, sell at bid) and pay slippage.
- Limit orders fill only when price trades THROUGH the limit by at least one tick (a touch is not
  a fill), or when the opposite quote is marketable. Fill price is the limit (or a better open on gaps).
- Stop orders trigger on touch and fill at the trigger (or the worse open on gaps), minus spread and slippage.
- If a bar could hit both stop and target, the stop is processed first.
- Fill quantity per bar is capped at `max_volume_participation_pct` of bar volume (partial fills).
- No leverage: entry notional is blocked from cash; shorts block the same notional.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from datetime import datetime, timedelta

from app.core.clock import Clock, to_ist
from app.core.trading_config import ExecutionModel
from app.execution.interfaces import (
    BrokerExecutionInterface,
    FillRecord,
    OrderPurpose,
    OrderSide,
    OrderStatus,
    OrderType,
    SimOrder,
    SimPosition,
)
from app.risk.charges import BrokerageModel, leg_charges

log = logging.getLogger(__name__)


class DuplicateOrderError(ValueError):
    pass


class OrderNotFound(KeyError):
    pass


def _round(px: float, tick: float, mode: str) -> float:
    n = px / tick
    n = math.ceil(n - 1e-9) if mode == "up" else math.floor(n + 1e-9)
    return round(n * tick, 2)


class PaperBroker(BrokerExecutionInterface):
    ENTRY_TIMEOUT_S = 90

    def __init__(self, initial_capital: float, execution: ExecutionModel, clock: Clock, *,
                 is_market_open: Callable[[datetime], bool] | None = None,
                 tick_size: Callable[[str], float] | None = None,
                 listener: Callable[[str, object], None] | None = None):
        self.initial_capital = float(initial_capital)
        self.ex = execution
        self.clock = clock
        self.is_market_open = is_market_open or (lambda ts: True)
        self.tick_size = tick_size or (lambda s: 0.05)
        self.listener = listener
        self.brokerage = BrokerageModel(execution.brokerage_model, execution.brokerage_flat_per_order,
                                        execution.brokerage_pct)
        self.orders: dict[str, SimOrder] = {}
        self.positions: dict[str, SimPosition] = {}
        self.cash = float(initial_capital)        # initial + realised gross - charges
        self.blocked = 0.0
        self.charges_total = 0.0
        self.realized_gross = 0.0
        self.kill_switch = False
        self._seq = 0
        self.last_price: dict[str, float] = {}

    # ------------------------------------------------------------------ helpers
    def _emit(self, event: str, obj) -> None:
        if self.listener:
            try:
                self.listener(event, obj)
            except Exception:  # persistence must not corrupt broker state
                log.exception("broker listener failed for %s", event)

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}"

    @property
    def reserved(self) -> float:
        tot = 0.0
        for o in self.orders.values():
            if o.purpose == OrderPurpose.ENTRY and o.status.is_active:
                tot += o.remaining * float(o.meta.get("ref_price") or o.limit_price or 0) * 1.002
        return tot

    def available_cash(self) -> float:
        return round(self.cash - self.blocked - self.reserved, 2)

    def equity(self) -> float:
        unreal = sum(p.unrealized(self.last_price.get(p.symbol, p.avg_entry_price))
                     for p in self.positions.values() if p.status == "OPEN")
        return round(self.cash + unreal, 2)

    def open_positions(self) -> list[SimPosition]:
        return [p for p in self.positions.values() if p.status == "OPEN"]

    def active_orders(self, symbol: str | None = None) -> list[SimOrder]:
        return [o for o in self.orders.values() if o.status.is_active and (symbol is None or o.symbol == symbol)]

    # ------------------------------------------------------------------ order API
    def submit_order(self, order: SimOrder) -> SimOrder:
        if order.client_order_id in self.orders:
            raise DuplicateOrderError(order.client_order_id)
        now = self.clock.now()
        order.submitted_at = order.submitted_at or now
        order.eligible_at = order.submitted_at + timedelta(milliseconds=self.ex.latency_ms)
        self.orders[order.client_order_id] = order
        reason = self._validate(order)
        if reason:
            order.status, order.reject_reason, order.closed_at = OrderStatus.REJECTED, reason, now
            self._emit("order_rejected", order)
            return order
        self._emit("order_submitted", order)
        return order

    def _validate(self, o: SimOrder) -> str | None:
        if o.quantity <= 0:
            return "INVALID_QUANTITY"
        if o.order_type == OrderType.LIMIT and not (o.limit_price and o.limit_price > 0):
            return "INVALID_LIMIT_PRICE"
        if o.order_type == OrderType.SL_M and not (o.trigger_price and o.trigger_price > 0):
            return "INVALID_TRIGGER_PRICE"
        if not self.is_market_open(o.submitted_at):
            return "MARKET_CLOSED"
        if o.purpose == OrderPurpose.ENTRY:
            if self.kill_switch:
                return "KILL_SWITCH_ACTIVE"
            ref = float(o.meta.get("ref_price") or o.limit_price or 0)
            if ref <= 0:
                return "MISSING_REFERENCE_PRICE"
            # reserved already includes this order (it's in self.orders) -> compare against cash - blocked
            need = sum(x.remaining * float(x.meta.get("ref_price") or x.limit_price or 0) * 1.002
                       for x in self.orders.values() if x.purpose == OrderPurpose.ENTRY and x.status.is_active)
            if need > self.cash - self.blocked:
                return "INSUFFICIENT_FUNDS"
            if any(p.symbol == o.symbol for p in self.open_positions()):
                return "POSITION_ALREADY_OPEN"
        else:
            pos = self.positions.get(o.position_id or "")
            if pos is None or pos.status != "OPEN":
                return "NO_OPEN_POSITION"
            if o.quantity > pos.open_quantity:
                return "QUANTITY_EXCEEDS_POSITION"
            expected = OrderSide.SELL if pos.side == "LONG" else OrderSide.BUY
            if o.side != expected:
                return "WRONG_SIDE_FOR_EXIT"
        return None

    def cancel_order(self, client_order_id: str, reason: str = "") -> SimOrder:
        o = self.orders.get(client_order_id)
        if o is None:
            raise OrderNotFound(client_order_id)
        if o.status.is_active:
            o.status, o.closed_at = OrderStatus.CANCELLED, self.clock.now()
            o.meta["cancel_reason"] = reason
            self._emit("order_cancelled", o)
        return o

    def modify_order(self, client_order_id: str, *, trigger_price=None, limit_price=None, quantity=None) -> SimOrder:
        o = self.orders.get(client_order_id)
        if o is None:
            raise OrderNotFound(client_order_id)
        if not o.status.is_active:
            raise ValueError(f"order {client_order_id} is {o.status}; cannot modify")
        if quantity is not None:
            if quantity < o.filled_quantity or quantity <= 0:
                raise ValueError("quantity below filled quantity")
            o.quantity = quantity
        if trigger_price is not None:
            o.trigger_price = trigger_price
        if limit_price is not None:
            o.limit_price = limit_price
        if o.remaining == 0:
            o.status, o.closed_at = OrderStatus.FILLED, self.clock.now()
        self._emit("order_modified", o)
        return o

    def submit_entry(self, *, client_order_id: str, symbol: str, side: str, quantity: int, ref_price: float,
                     stop: float, target: float, signal_key: str | None = None, meta: dict | None = None) -> SimOrder:
        now = self.clock.now()
        o = SimOrder(client_order_id, symbol, OrderSide.BUY if side == "LONG" else OrderSide.SELL, OrderType.MARKET,
                     int(quantity), OrderPurpose.ENTRY, now, now, signal_key=signal_key, bracket_stop=stop,
                     bracket_target=target, meta={"ref_price": ref_price, **(meta or {})})
        return self.submit_order(o)

    def exit_position(self, position_id: str, reason: str) -> SimOrder | None:
        pos = self.positions.get(position_id)
        if pos is None or pos.status != "OPEN":
            return None
        for o in self.active_orders(pos.symbol):
            if o.position_id == position_id:
                self.cancel_order(o.client_order_id, f"exit:{reason}")
        pos.meta["pending_exit_reason"] = reason
        now = self.clock.now()
        o = SimOrder(f"{position_id}-EXIT-{self._next_id('')}", pos.symbol,
                     OrderSide.SELL if pos.side == "LONG" else OrderSide.BUY, OrderType.MARKET, pos.open_quantity,
                     OrderPurpose.EXIT, now, now, position_id=position_id, meta={"reason": reason})
        return self.submit_order(o)

    def modify_stop(self, position_id: str, new_stop: float) -> bool:
        pos = self.positions.get(position_id)
        if pos is None or pos.status != "OPEN":
            return False
        for o in self.active_orders(pos.symbol):
            if o.position_id == position_id and o.purpose == OrderPurpose.STOP:
                self.modify_order(o.client_order_id, trigger_price=new_stop)
                pos.stop_loss = new_stop
                self._emit("position_updated", pos)
                return True
        return False

    def flatten_all(self, reason: str) -> list[SimOrder]:
        out = []
        for o in self.active_orders():
            if o.purpose == OrderPurpose.ENTRY:
                self.cancel_order(o.client_order_id, reason)
        for p in self.open_positions():
            x = self.exit_position(p.position_id, reason)
            if x:
                out.append(x)
        return out

    # ------------------------------------------------------------------ market data processing
    def _price_cross(self, side: OrderSide, ref: float, tick: float, bid=None, ask=None) -> float:
        slip = self.ex.slippage_bps / 1e4
        half = self.ex.assumed_spread_bps / 2 / 1e4
        if side == OrderSide.BUY:
            base = ask if ask else ref * (1 + half)
            return _round(base * (1 + slip), tick, "up")
        base = bid if bid else ref * (1 - half)
        return _round(base * (1 - slip), tick, "down")

    def _track(self, symbol: str, high: float, low: float, last: float) -> None:
        self.last_price[symbol] = last
        for p in self.open_positions():
            if p.symbol != symbol:
                continue
            p.last_price = last
            if p.side == "LONG":
                p.max_favorable_price = max(p.max_favorable_price or high, high)
                p.max_adverse_price = min(p.max_adverse_price or low, low)
            else:
                p.max_favorable_price = min(p.max_favorable_price or low, low)
                p.max_adverse_price = max(p.max_adverse_price or high, high)

    def _expire_entries(self, symbol: str, now: datetime) -> None:
        for o in self.active_orders(symbol):
            if o.purpose == OrderPurpose.ENTRY and (now - o.submitted_at).total_seconds() > self.ENTRY_TIMEOUT_S:
                self.cancel_order(o.client_order_id, "ENTRY_TIMEOUT_REMAINDER" if o.filled_quantity else "ENTRY_TIMEOUT")

    @staticmethod
    def _priority(o: SimOrder) -> int:
        return {OrderType.MARKET: 0, OrderType.SL_M: 1, OrderType.LIMIT: 2}[o.order_type]

    def on_bar(self, symbol: str, bar_start: datetime, o: float, h: float, low: float, c: float, volume: float) -> None:
        """Process a completed 1m bar [bar_start, bar_start+1m)."""
        bar_end = bar_start + timedelta(minutes=1)
        tick = self.tick_size(symbol)
        cap_total = int(volume * self.ex.max_volume_participation_pct / 100) if volume > 0 else 0
        used = 0
        processed: set[str] = set()
        while True:
            pending = sorted((x for x in self.active_orders(symbol)
                              if x.eligible_at < bar_end and x.client_order_id not in processed),
                             key=lambda x: (self._priority(x), x.submitted_at))
            if not pending:
                break
            x = pending[0]
            processed.add(x.client_order_id)
            if cap_total - used <= 0:
                continue
            avail = cap_total - used
            early = (x.eligible_at - bar_start).total_seconds() <= 5
            px = None
            if x.order_type == OrderType.MARKET:
                ref = o if early else (max(o, c) if x.side == OrderSide.BUY else min(o, c))
                px = self._price_cross(x.side, ref, tick)
            elif x.order_type == OrderType.SL_M:
                t = x.trigger_price
                if x.side == OrderSide.SELL and (o <= t or low <= t):
                    px = self._price_cross(OrderSide.SELL, o if o <= t else t, tick)
                elif x.side == OrderSide.BUY and (o >= t or h >= t):
                    px = self._price_cross(OrderSide.BUY, o if o >= t else t, tick)
            elif x.order_type == OrderType.LIMIT:
                lim = x.limit_price
                through = tick if self.ex.limit_fill_requires_trade_through else 0.0
                if x.side == OrderSide.SELL and (o >= lim or h >= lim + through - 1e-9):
                    px = max(lim, o) if o >= lim else lim
                elif x.side == OrderSide.BUY and (o <= lim or low <= lim - through + 1e-9):
                    px = min(lim, o) if o <= lim else lim
            if px is None:
                continue
            q = min(x.remaining, avail)
            used += q
            self._fill(x, q, px, max(x.eligible_at, bar_start))
            # newly created bracket orders can trigger later in the same bar
        self._track(symbol, h, low, c)
        self._expire_entries(symbol, bar_end)

    def on_tick(self, symbol: str, ts: datetime, ltp: float, bid: float | None = None, ask: float | None = None,
                bid_qty: int | None = None, ask_qty: int | None = None) -> None:
        tick = self.tick_size(symbol)
        for x in sorted(self.active_orders(symbol), key=lambda x: (self._priority(x), x.submitted_at)):
            if x.eligible_at > ts or not x.status.is_active:
                continue
            px, avail = None, x.remaining
            if x.order_type == OrderType.MARKET:
                px = self._price_cross(x.side, ltp, tick, bid, ask)
                avail = (ask_qty if x.side == OrderSide.BUY else bid_qty) or x.remaining
            elif x.order_type == OrderType.SL_M:
                if (x.side == OrderSide.SELL and ltp <= x.trigger_price) or (x.side == OrderSide.BUY and ltp >= x.trigger_price):
                    px = self._price_cross(x.side, ltp, tick, bid, ask)
            elif x.order_type == OrderType.LIMIT:
                lim = x.limit_price
                if x.side == OrderSide.SELL and ((bid is not None and bid >= lim) or ltp >= lim + tick):
                    px = lim
                elif x.side == OrderSide.BUY and ((ask is not None and ask <= lim) or ltp <= lim - tick):
                    px = lim
            if px is not None:
                self._fill(x, min(x.remaining, max(1, int(avail))), px, ts)
        self._track(symbol, ltp, ltp, ltp)
        self._expire_entries(symbol, ts)

    # ------------------------------------------------------------------ fills
    def _fill(self, o: SimOrder, qty: int, price: float, ts: datetime) -> None:
        if qty <= 0:
            return
        ch = leg_charges(str(o.side), price, qty, to_ist(ts).date(), self.brokerage)
        o.fills.append(FillRecord(ts, qty, price, ch.total, ch.to_dict()))
        prev = o.filled_quantity
        o.filled_quantity += qty
        o.avg_fill_price = round(((o.avg_fill_price or 0) * prev + price * qty) / o.filled_quantity, 4)
        o.status = OrderStatus.FILLED if o.remaining == 0 else OrderStatus.PARTIALLY_FILLED
        if o.status == OrderStatus.FILLED:
            o.closed_at = ts
        self.cash -= ch.total
        self.charges_total += ch.total
        if o.purpose == OrderPurpose.ENTRY:
            self._on_entry_fill(o, qty, price, ts, ch.total)
        else:
            self._on_exit_fill(o, qty, price, ts, ch.total)
        self._emit("order_filled" if o.status == OrderStatus.FILLED else "order_partially_filled", o)

    def _on_entry_fill(self, o: SimOrder, qty: int, price: float, ts: datetime, charges: float) -> None:
        side = "LONG" if o.side == OrderSide.BUY else "SHORT"
        self.blocked += qty * price
        tick = self.tick_size(o.symbol)
        pos = self.positions.get(o.position_id or "")
        if pos is None:
            planned = float(o.meta.get("ref_price") or price)
            d_stop = abs(planned - o.bracket_stop)
            d_tgt = abs(o.bracket_target - planned)
            sign = 1 if side == "LONG" else -1
            stop = _round(price - sign * d_stop, tick, "down" if side == "LONG" else "up")
            target = _round(price + sign * d_tgt, tick, "up" if side == "LONG" else "down")
            pid = self._next_id("P")
            pos = SimPosition(pid, o.symbol, side, qty, qty, price, stop, stop, target, ts, o.signal_key,
                              max_favorable_price=price, max_adverse_price=price, last_price=price,
                              meta={k: v for k, v in o.meta.items() if k != "ref_price"})
            pos.charges += charges
            self.positions[pid] = pos
            o.position_id = pid
            self._emit("position_opened", pos)
            exit_side = OrderSide.SELL if side == "LONG" else OrderSide.BUY
            now = ts
            self.submit_order(SimOrder(f"{pid}-SL", o.symbol, exit_side, OrderType.SL_M, qty, OrderPurpose.STOP, now, now,
                                       trigger_price=stop, position_id=pid, oco_group=pid))
            self.submit_order(SimOrder(f"{pid}-TGT", o.symbol, exit_side, OrderType.LIMIT, qty, OrderPurpose.TARGET, now,
                                       now, limit_price=target, position_id=pid, oco_group=pid))
        else:
            tot = pos.open_quantity + qty
            pos.avg_entry_price = round((pos.avg_entry_price * pos.open_quantity + price * qty) / tot, 4)
            pos.open_quantity = tot
            pos.quantity += qty
            pos.charges += charges
            for b in self.active_orders(o.symbol):
                if b.position_id == pos.position_id and b.purpose in (OrderPurpose.STOP, OrderPurpose.TARGET):
                    self.modify_order(b.client_order_id, quantity=b.filled_quantity + pos.open_quantity)
            self._emit("position_updated", pos)

    def _on_exit_fill(self, o: SimOrder, qty: int, price: float, ts: datetime, charges: float) -> None:
        pos = self.positions[o.position_id]
        sign = 1 if pos.side == "LONG" else -1
        gross = (price - pos.avg_entry_price) * sign * qty
        self.blocked -= qty * pos.avg_entry_price
        self.cash += gross
        self.realized_gross += gross
        pos.realized_pnl += gross
        pos.charges += charges
        pos.avg_exit_price = round(((pos.avg_exit_price or 0) * pos.exit_qty + price * qty) / (pos.exit_qty + qty), 4)
        pos.exit_qty += qty
        pos.open_quantity -= qty
        if pos.open_quantity <= 0:
            pos.status, pos.closed_at = "CLOSED", ts
            pos.exit_reason = {OrderPurpose.STOP: "STOP_LOSS", OrderPurpose.TARGET: "TARGET"}.get(
                o.purpose, o.meta.get("reason") or pos.meta.get("pending_exit_reason") or "EXIT")
            if o.purpose == OrderPurpose.STOP and pos.stop_loss != pos.initial_stop:
                pos.exit_reason = "TRAILING_STOP"
            for b in self.active_orders(pos.symbol):
                if b.position_id == pos.position_id:
                    self.cancel_order(b.client_order_id, "OCO")
            if abs(self.blocked) < 1e-6:
                self.blocked = 0.0
            self._emit("position_closed", pos)
        else:
            for b in self.active_orders(pos.symbol):
                if b.position_id == pos.position_id and b is not o and b.purpose != OrderPurpose.ENTRY:
                    self.modify_order(b.client_order_id, quantity=b.filled_quantity + min(b.remaining, pos.open_quantity))
            self._emit("position_updated", pos)

    def force_close(self, position_id: str, price: float, ts: datetime, reason: str) -> None:
        """Last-resort close at a known price (end of data / end of session with no further bars)."""
        pos = self.positions.get(position_id)
        if pos is None or pos.status != "OPEN":
            return
        for o in self.active_orders(pos.symbol):
            if o.position_id == position_id:
                self.cancel_order(o.client_order_id, f"force:{reason}")
        side = OrderSide.SELL if pos.side == "LONG" else OrderSide.BUY
        o = SimOrder(f"{position_id}-FORCE", pos.symbol, side, OrderType.MARKET, pos.open_quantity, OrderPurpose.EXIT,
                     ts, ts, position_id=position_id, meta={"reason": reason})
        self.orders[o.client_order_id] = o
        self._emit("order_submitted", o)
        self._fill(o, pos.open_quantity, self._price_cross(side, price, self.tick_size(pos.symbol)), ts)

    # ------------------------------------------------------------------ reconciliation
    def reconcile(self) -> list[str]:
        """Internal consistency checks; returns a list of problems (empty = consistent)."""
        issues = []
        exp_blocked = sum(p.open_quantity * p.avg_entry_price for p in self.open_positions())
        if abs(exp_blocked - self.blocked) > 0.01:
            issues.append(f"blocked {self.blocked:.2f} != open notional {exp_blocked:.2f}")
        exp_cash = self.initial_capital + self.realized_gross - self.charges_total
        if abs(exp_cash - self.cash) > 0.01:
            issues.append(f"cash {self.cash:.2f} != expected {exp_cash:.2f}")
        for p in self.open_positions():
            prot = [o for o in self.active_orders(p.symbol) if o.position_id == p.position_id and o.purpose == OrderPurpose.STOP]
            if not prot and not any(o.purpose == OrderPurpose.EXIT and o.position_id == p.position_id
                                    for o in self.active_orders(p.symbol)):
                issues.append(f"position {p.position_id} has no protective stop")
        return issues
