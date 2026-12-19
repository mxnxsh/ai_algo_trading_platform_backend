"""Provider-independent market data interfaces and value types."""
from __future__ import annotations

import abc
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

import pandas as pd


class DataSource(StrEnum):
    MOCK = "mock"          # synthetic random-walk data. NOT real market data.
    CSV = "csv"            # user-imported historical file
    CSV_REPLAY = "csv_replay"
    DHAN = "dhan"          # broker feed (real market data)
    SYNTHETIC = "synthetic"  # generated for tests/backtest mechanics checks

    @property
    def is_real(self) -> bool:
        return self in (DataSource.DHAN, DataSource.CSV, DataSource.CSV_REPLAY)


@dataclass(frozen=True, slots=True)
class Tick:
    symbol: str
    ts: datetime          # exchange/last-trade time, tz-aware UTC
    ltp: float
    volume: int = 0       # traded qty in this tick (incremental) if known
    cum_volume: int | None = None
    bid: float | None = None
    ask: float | None = None
    bid_qty: int | None = None
    ask_qty: int | None = None
    received_at: datetime | None = None
    source: DataSource = DataSource.MOCK


@dataclass(frozen=True, slots=True)
class Candle:
    symbol: str
    ts: datetime          # bar start, tz-aware UTC
    open: float
    high: float
    low: float
    close: float
    volume: int
    timeframe: str = "1m"
    source: DataSource = DataSource.MOCK
    is_filled_gap: bool = False


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    ts: datetime
    ltp: float
    bid: float | None
    ask: float | None
    bid_qty: int | None = None
    ask_qty: int | None = None
    source: DataSource = DataSource.MOCK

    @property
    def spread_pct(self) -> float | None:
        if self.bid is None or self.ask is None or self.bid <= 0 or self.ask < self.bid:
            return None
        mid = (self.bid + self.ask) / 2
        return (self.ask - self.bid) / mid * 100


@dataclass
class ProviderStatus:
    name: str
    source: DataSource
    connected: bool = False
    authenticated: bool | None = None
    last_message_at: datetime | None = None
    reconnects: int = 0
    last_error: str | None = None
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "source": str(self.source), "is_real_data": self.source.is_real,
            "connected": self.connected, "authenticated": self.authenticated,
            "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
            "reconnects": self.reconnects, "last_error": self.last_error, "details": self.details,
        }


class MarketEvent:
    """Union wrapper streamed into the engine."""

    __slots__ = ("kind", "tick", "candle")

    def __init__(self, kind: str, tick: Tick | None = None, candle: Candle | None = None):
        self.kind = kind  # "tick" | "candle" | "heartbeat"
        self.tick = tick
        self.candle = candle


class MarketDataProvider(abc.ABC):
    """Streaming real-time data."""

    status: ProviderStatus

    @abc.abstractmethod
    async def connect(self, symbols: list[str]) -> None: ...

    @abc.abstractmethod
    def stream(self) -> AsyncIterator[MarketEvent]: ...

    @abc.abstractmethod
    async def close(self) -> None: ...

    def latest_quote(self, symbol: str) -> Quote | None:
        return None


class HistoricalDataProvider(abc.ABC):
    @abc.abstractmethod
    def get_candles(self, symbol: str, start: date, end: date, timeframe: str = "1m") -> pd.DataFrame:
        """Return DataFrame indexed by tz-aware UTC bar start with open/high/low/close/volume."""


class BrokerDataProvider(abc.ABC):
    """Broker account data (funds, positions). Read-only in this release."""

    @abc.abstractmethod
    async def get_funds(self) -> dict: ...

    @abc.abstractmethod
    async def get_positions(self) -> list[dict]: ...


CANDLE_COLUMNS = ["open", "high", "low", "close", "volume"]
