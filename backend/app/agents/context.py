"""Read-only data access for agents.

Agents receive an AgentContext. It exposes market data *as of the decision time* and account
state. It deliberately has no method that places orders: only the graph's `execute` node calls
the ExecutionGateway, and that gateway re-runs the risk engine itself.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

from app.core.trading_config import TradingConfig
from app.market_data.base import Quote
from app.risk.engine import AccountState
from app.strategies.base import Strategy


@dataclass
class StockMeta:
    symbol: str
    sector: str | None = None
    tick_size: float = 0.05
    shortable: bool = True


@dataclass
class NewsRecord:
    article_id: int | str
    symbol: str | None            # None = market-wide
    headline: str
    sentiment: str
    sentiment_confidence: float
    sentiment_model: str
    event_category: str
    impact_score: float
    published_at: datetime
    ingested_at: datetime | None
    source_url: str | None = None
    source_name: str | None = None
    is_mock: bool = False
    summary: str | None = None


@dataclass
class NewsQueryResult:
    provider_status: str               # AVAILABLE, UNAVAILABLE, DEGRADED
    records: list[NewsRecord] = field(default_factory=list)
    detail: str = ""


class AgentContext(abc.ABC):
    config: TradingConfig
    strategy: Strategy

    @abc.abstractmethod
    def now(self) -> datetime: ...

    @abc.abstractmethod
    def features(self, symbol: str, as_of_bar: datetime) -> tuple[pd.DataFrame, int] | None:
        """Prepared strategy features and the row position of `as_of_bar`. Rows after it must be ignored."""

    @abc.abstractmethod
    def index_features(self, as_of_bar: datetime) -> tuple[pd.DataFrame, int] | None: ...

    @abc.abstractmethod
    def universe_rows(self, as_of_bar: datetime) -> dict[str, pd.Series]:
        """Latest completed row (<= as_of_bar) per watchlist symbol, plus 'day_open'."""

    @abc.abstractmethod
    def stock_meta(self, symbol: str) -> StockMeta: ...

    @abc.abstractmethod
    def quote(self, symbol: str) -> Quote | None: ...

    @abc.abstractmethod
    def news(self, symbol: str, as_of: datetime, lookback_hours: int) -> NewsQueryResult: ...

    @abc.abstractmethod
    def account_state(self) -> AccountState: ...

    # ---- graph side effects (implemented by engine / backtester)
    def claim_signal(self, signal_key: str, attempt: int) -> bool:
        return True

    def audit(self, run_id: str, output, started: datetime, finished: datetime) -> None:  # noqa: B027
        pass

    async def execute(self, state: dict) -> dict:
        return {"status": "NOT_EXECUTED", "reason": "no execution gateway configured"}

    async def on_rejected(self, state: dict) -> None:  # noqa: B027
        pass

    async def on_wait(self, state: dict) -> None:  # noqa: B027
        pass
