"""Broker execution interface and order/position value types."""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL_M = "SL_M"          # stop-loss market


class OrderStatus(StrEnum):
    OPEN = "OPEN"                     # accepted, waiting (latency or price)
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"

    @property
    def is_active(self) -> bool:
        return self in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)


class OrderPurpose(StrEnum):
    ENTRY = "ENTRY"
    STOP = "STOP"
    TARGET = "TARGET"
    EXIT = "EXIT"


@dataclass
class FillRecord:
    ts: datetime
    quantity: int
    price: float
    charges: float
    charges_detail: dict = field(default_factory=dict)


@dataclass
class SimOrder:
    client_order_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    quantity: int
    purpose: OrderPurpose
    submitted_at: datetime
    eligible_at: datetime
    limit_price: float | None = None
    trigger_price: float | None = None
    status: OrderStatus = OrderStatus.OPEN
    filled_quantity: int = 0
    avg_fill_price: float | None = None
    reject_reason: str | None = None
    position_id: str | None = None
    signal_key: str | None = None
    bracket_stop: float | None = None      # entry orders: protective levels to attach after fill
    bracket_target: float | None = None
    oco_group: str | None = None
    closed_at: datetime | None = None
    fills: list[FillRecord] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    db_id: int | None = None

    @property
    def remaining(self) -> int:
        return self.quantity - self.filled_quantity


@dataclass
class SimPosition:
    position_id: str
    symbol: str
    side: str                       # LONG | SHORT
    quantity: int                   # total entered
    open_quantity: int
    avg_entry_price: float
    initial_stop: float
    stop_loss: float
    target_price: float
    opened_at: datetime
    signal_key: str | None = None
    status: str = "OPEN"
    closed_at: datetime | None = None
    exit_qty: int = 0
    avg_exit_price: float | None = None
    realized_pnl: float = 0.0       # gross price P&L
    charges: float = 0.0
    exit_reason: str | None = None
    max_favorable_price: float = 0.0
    max_adverse_price: float = 0.0
    last_price: float | None = None
    meta: dict = field(default_factory=dict)
    db_id: int | None = None

    @property
    def net_pnl(self) -> float:
        return round(self.realized_pnl - self.charges, 4)

    def unrealized(self, price: float) -> float:
        sign = 1 if self.side == "LONG" else -1
        return (price - self.avg_entry_price) * sign * self.open_quantity


class BrokerExecutionInterface(abc.ABC):
    @abc.abstractmethod
    def submit_order(self, order: SimOrder) -> SimOrder: ...

    @abc.abstractmethod
    def cancel_order(self, client_order_id: str, reason: str = "") -> SimOrder: ...

    @abc.abstractmethod
    def modify_order(self, client_order_id: str, *, trigger_price: float | None = None,
                     limit_price: float | None = None, quantity: int | None = None) -> SimOrder: ...

    @abc.abstractmethod
    def open_positions(self) -> list[SimPosition]: ...
