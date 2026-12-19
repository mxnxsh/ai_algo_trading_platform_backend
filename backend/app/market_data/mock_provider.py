"""MOCK market data. Synthetic random walk. Every object it emits carries source=MOCK.

Use only for development and UI work. It is NOT real market data and sessions using it are
never eligible for the 60-day validation.
"""
from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from app.core.clock import IST, Clock, utcnow
from app.market_data.base import (
    DataSource,
    MarketDataProvider,
    MarketEvent,
    ProviderStatus,
    Quote,
    Tick,
)

BASE_PRICES = {
    "NIFTY50": 24000.0, "RELIANCE": 1450.0, "HDFCBANK": 1700.0, "ICICIBANK": 1300.0, "INFY": 1600.0,
    "TCS": 3500.0, "SBIN": 800.0, "AXISBANK": 1150.0, "KOTAKBANK": 1800.0, "LT": 3600.0, "ITC": 420.0,
    "BHARTIARTL": 1900.0, "HINDUNILVR": 2400.0, "BAJFINANCE": 900.0, "MARUTI": 12500.0, "TATASTEEL": 150.0,
}


def _intraday_volume_profile(n: int) -> np.ndarray:
    x = np.linspace(0, 1, n)
    return 0.6 + 1.8 * (x - 0.5) ** 2 * 4 / 4 + 0.8 * np.exp(-x * 12)  # U-shape with opening burst


def generate_synthetic_day(symbol: str, day: date, seed: int, start_price: float | None = None,
                           source: DataSource = DataSource.SYNTHETIC, drift_regime: float | None = None) -> pd.DataFrame:
    """One NSE session (09:15–15:29 IST) of 1m OHLCV with regime-switching drift and vol clustering."""
    rng = np.random.default_rng(seed)
    n = 375
    price = start_price or BASE_PRICES.get(symbol, 1000.0)
    idx = pd.date_range(datetime.combine(day, time(9, 15), IST), periods=n, freq="1min").tz_convert("UTC")
    regime = drift_regime if drift_regime is not None else rng.choice([-1.0, 0.0, 0.0, 1.0])
    vol = 0.0009 if symbol != "NIFTY50" else 0.0005
    rets = np.empty(n)
    sigma = vol
    for i in range(n):
        if rng.random() < 0.02:
            regime = rng.choice([-1.0, 0.0, 1.0])
        sigma = 0.94 * sigma + 0.06 * vol * (1 + abs(rng.standard_normal()))
        rets[i] = regime * vol * 0.12 + sigma * rng.standard_t(5) / math.sqrt(5 / 3)
    closes = price * np.exp(np.cumsum(rets))
    opens = np.concatenate([[price * (1 + rng.normal(0, vol))], closes[:-1]])
    wick = np.abs(rng.normal(0, vol * 0.6, n)) * closes
    highs = np.maximum(opens, closes) + wick
    lows = np.minimum(opens, closes) - np.abs(rng.normal(0, vol * 0.6, n)) * closes
    base_vol = 2_000_000 / n if symbol != "NIFTY50" else 0
    volume = (base_vol * _intraday_volume_profile(n) * rng.lognormal(0, 0.35, n)).astype(np.int64)
    return pd.DataFrame({"open": opens.round(2), "high": highs.round(2), "low": lows.round(2),
                         "close": closes.round(2), "volume": volume}, index=idx)


def generate_synthetic_history(symbols: list[str], days: list[date], seed: int = 7,
                               source: DataSource = DataSource.SYNTHETIC) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for si, sym in enumerate(symbols):
        frames, last = [], None
        for di, d in enumerate(days):
            df = generate_synthetic_day(sym, d, seed + si * 1000 + di, start_price=last, source=source)
            last = float(df["close"].iloc[-1]) * (1 + np.random.default_rng(seed + di).normal(0, 0.004))
            frames.append(df)
        out[sym] = pd.concat(frames) if frames else pd.DataFrame()
    return out


class MockMarketDataProvider(MarketDataProvider):
    """Real-time synthetic ticks during market hours, one tick per symbol per `interval` seconds."""

    def __init__(self, clock: Clock | None = None, seed: int = 42, interval: float = 1.0):
        self.clock = clock or Clock()
        self.rng = np.random.default_rng(seed)
        self.interval = interval
        self.symbols: list[str] = []
        self.prices: dict[str, float] = {}
        self.cum_vol: dict[str, int] = {}
        self.quotes: dict[str, Quote] = {}
        self.status = ProviderStatus(name="mock", source=DataSource.MOCK,
                                     details={"warning": "SYNTHETIC DATA - not real market prices"})
        self._running = False

    async def connect(self, symbols: list[str]) -> None:
        self.symbols = list(symbols)
        for s in symbols:
            self.prices.setdefault(s, BASE_PRICES.get(s, 1000.0))
            self.cum_vol.setdefault(s, 0)
        self.status.connected = True
        self.status.authenticated = True
        self._running = True

    def _step(self, sym: str, now: datetime) -> Tick:
        p = self.prices[sym]
        vol = 0.00025 if sym != "NIFTY50" else 0.00012
        p *= math.exp(self.rng.normal(0, vol))
        p = round(p, 2)
        self.prices[sym] = p
        q = int(self.rng.lognormal(6, 0.8)) if sym != "NIFTY50" else 0
        self.cum_vol[sym] += q
        spread = max(0.05, round(p * 0.0003 / 0.05) * 0.05)
        bid, ask = round(p - spread / 2, 2), round(p + spread / 2, 2)
        t = Tick(sym, now, p, volume=q, cum_volume=None, bid=bid, ask=ask,
                 bid_qty=int(self.rng.integers(50, 2000)), ask_qty=int(self.rng.integers(50, 2000)),
                 received_at=now, source=DataSource.MOCK)
        self.quotes[sym] = Quote(sym, now, p, bid, ask, t.bid_qty, t.ask_qty, DataSource.MOCK)
        return t

    async def stream(self) -> AsyncIterator[MarketEvent]:
        while self._running:
            now = self.clock.now()
            for s in self.symbols:
                yield MarketEvent("tick", tick=self._step(s, now))
            self.status.last_message_at = now
            yield MarketEvent("heartbeat")
            await asyncio.sleep(self.interval)

    def latest_quote(self, symbol: str) -> Quote | None:
        return self.quotes.get(symbol)

    async def close(self) -> None:
        self._running = False
        self.status.connected = False


def mock_seed_history(symbols: list[str], end_day: date, n_days: int = 3, seed: int = 42) -> dict[str, pd.DataFrame]:
    days, d = [], end_day
    while len(days) < n_days:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            days.append(d)
    return generate_synthetic_history(symbols, sorted(days), seed=seed, source=DataSource.MOCK)


__all__ = ["MockMarketDataProvider", "generate_synthetic_day", "generate_synthetic_history", "utcnow"]
