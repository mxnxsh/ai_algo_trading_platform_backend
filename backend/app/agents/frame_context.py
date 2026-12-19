"""AgentContext backed by in-memory prepared feature frames (used by backtests and the paper engine)."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import pandas as pd

from app.agents.context import AgentContext, NewsQueryResult, StockMeta
from app.core.trading_config import TradingConfig
from app.market_data.base import Quote
from app.risk.engine import AccountState
from app.strategies.base import Strategy


def add_day_open(feats: pd.DataFrame) -> pd.DataFrame:
    days = feats.index.tz_convert("Asia/Kolkata").date
    feats["day_open"] = feats["open"].groupby(days).transform("first").to_numpy()
    return feats


class FrameContext(AgentContext):
    def __init__(self, config: TradingConfig, strategy: Strategy, *, now: Callable[[], datetime],
                 account: Callable[[], AccountState], meta: dict[str, StockMeta],
                 quote: Callable[[str], Quote | None] | None = None,
                 news: Callable[[str, datetime, int], NewsQueryResult] | None = None,
                 index_symbol: str = "NIFTY50"):
        self.config = config
        self.strategy = strategy
        self._now = now
        self._account = account
        self._meta = meta
        self._quote = quote or (lambda s: None)
        self._news = news or (lambda s, t, h: NewsQueryResult("UNAVAILABLE", [], "no news source configured"))
        self.index_symbol = index_symbol
        self.frames: dict[str, pd.DataFrame] = {}

    def set_frame(self, symbol: str, feats: pd.DataFrame) -> None:
        self.frames[symbol] = add_day_open(feats) if "day_open" not in feats.columns else feats

    def now(self) -> datetime:
        return self._now()

    def _locate(self, symbol: str, as_of_bar: datetime) -> tuple[pd.DataFrame, int] | None:
        f = self.frames.get(symbol)
        if f is None or f.empty:
            return None
        pos = int(f.index.searchsorted(pd.Timestamp(as_of_bar), side="right")) - 1
        if pos < 0:
            return None
        return f, pos

    def features(self, symbol: str, as_of_bar: datetime):
        return self._locate(symbol, as_of_bar)

    def index_features(self, as_of_bar: datetime):
        return self._locate(self.index_symbol, as_of_bar)

    def universe_rows(self, as_of_bar: datetime) -> dict[str, pd.Series]:
        out = {}
        for sym in self.frames:
            if sym == self.index_symbol:
                continue
            got = self._locate(sym, as_of_bar)
            if got is not None:
                f, i = got
                if f.index[i].tz_convert("Asia/Kolkata").date() == pd.Timestamp(as_of_bar).tz_convert("Asia/Kolkata").date():
                    out[sym] = f.iloc[i]
        return out

    def stock_meta(self, symbol: str) -> StockMeta:
        return self._meta.get(symbol) or StockMeta(symbol)

    def quote(self, symbol: str) -> Quote | None:
        return self._quote(symbol)

    def news(self, symbol: str, as_of: datetime, lookback_hours: int) -> NewsQueryResult:
        return self._news(symbol, as_of, lookback_hours)

    def account_state(self) -> AccountState:
        return self._account()
