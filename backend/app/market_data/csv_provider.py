"""CSV historical import and replay.

Accepted formats (one file per symbol `<SYMBOL>.csv`, or one file with a `symbol` column):
    timestamp,open,high,low,close,volume[,symbol]
`timestamp` may be ISO-8601 with offset, or naive (interpreted as Asia/Kolkata).
Optional `bid,ask` columns are carried through for spread modelling.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path

import pandas as pd

from app.core.clock import IST, Clock, SimulatedClock
from app.market_data.base import (
    Candle,
    DataSource,
    HistoricalDataProvider,
    MarketDataProvider,
    MarketEvent,
    ProviderStatus,
    Quote,
)
from app.market_data.validation import DataQualityReport, clean_candles

REQUIRED = ["timestamp", "open", "high", "low", "close", "volume"]


def read_candle_csv(path: Path, symbol: str | None = None) -> dict[str, pd.DataFrame]:
    raw = pd.read_csv(path)
    raw.columns = [c.strip().lower() for c in raw.columns]
    if "datetime" in raw.columns and "timestamp" not in raw.columns:
        raw = raw.rename(columns={"datetime": "timestamp"})
    missing = [c for c in REQUIRED if c not in raw.columns]
    if missing:
        raise ValueError(f"{path.name}: missing columns {missing}")
    ts = pd.to_datetime(raw["timestamp"], utc=False, format="mixed")
    if getattr(ts.dt, "tz", None) is None:
        ts = ts.dt.tz_localize(IST)
    raw.index = pd.DatetimeIndex(ts).tz_convert("UTC")
    cols = ["open", "high", "low", "close", "volume"] + [c for c in ("bid", "ask") if c in raw.columns]
    if "symbol" in raw.columns:
        return {str(s).upper(): g[cols].astype(float) for s, g in raw.groupby("symbol")}
    sym = (symbol or path.stem).upper()
    return {sym: raw[cols].astype(float)}


class CsvHistoricalProvider(HistoricalDataProvider):
    def __init__(self, directory: Path, calendar=None):
        self.directory = Path(directory)
        self.calendar = calendar
        self._cache: dict[str, pd.DataFrame] = {}
        self.quality: dict[str, DataQualityReport] = {}

    def available_symbols(self) -> list[str]:
        return sorted(p.stem.upper() for p in self.directory.glob("*.csv"))

    def _load(self, symbol: str) -> pd.DataFrame:
        if symbol not in self._cache:
            path = self.directory / f"{symbol}.csv"
            if not path.exists():
                raise FileNotFoundError(f"no CSV for {symbol} in {self.directory}")
            df = read_candle_csv(path, symbol)[symbol]
            df, rep = clean_candles(df, self.calendar)
            self.quality[symbol] = rep
            self._cache[symbol] = df
        return self._cache[symbol]

    def get_candles(self, symbol: str, start: date, end: date, timeframe: str = "1m") -> pd.DataFrame:
        df = self._load(symbol)
        ist_dates = df.index.tz_convert(IST).date
        mask = (ist_dates >= start) & (ist_dates <= end)
        return df[mask]


class CsvReplayProvider(MarketDataProvider):
    """Streams completed 1m candles in timestamp order, driving a SimulatedClock.

    Data is real if the CSV is real; the session is still labelled csv_replay (not live) and is
    not eligible for the 60-day validation.
    """

    def __init__(self, frames: dict[str, pd.DataFrame], clock: SimulatedClock, speed: float = 60.0):
        self.frames = frames
        self.clock = clock
        self.speed = speed
        self.status = ProviderStatus(name="csv_replay", source=DataSource.CSV_REPLAY)
        self._quotes: dict[str, Quote] = {}
        self._running = False

    async def connect(self, symbols: list[str]) -> None:
        self.frames = {s: f for s, f in self.frames.items() if s in symbols}
        self.status.connected = True
        self._running = True

    async def stream(self) -> AsyncIterator[MarketEvent]:
        rows = []
        for sym, df in self.frames.items():
            for ts, r in df.iterrows():
                rows.append((ts, sym, r))
        rows.sort(key=lambda x: (x[0], x[1]))
        prev_ts = None
        for ts, sym, r in rows:
            if not self._running:
                break
            close_time = ts.to_pydatetime() + pd.Timedelta(minutes=1)
            if prev_ts is not None and close_time > prev_ts and self.speed > 0:
                await asyncio.sleep(min(2.0, (close_time - prev_ts).total_seconds() / self.speed))
            if self.clock.now() < close_time:
                self.clock.set(close_time)
            prev_ts = close_time
            bid = r.get("bid") if "bid" in r else None
            ask = r.get("ask") if "ask" in r else None
            self._quotes[sym] = Quote(sym, close_time, float(r["close"]),
                                      None if bid is None or pd.isna(bid) else float(bid),
                                      None if ask is None or pd.isna(ask) else float(ask),
                                      source=DataSource.CSV_REPLAY)
            self.status.last_message_at = close_time
            yield MarketEvent("candle", candle=Candle(sym, ts.to_pydatetime(), float(r["open"]), float(r["high"]),
                                                      float(r["low"]), float(r["close"]), int(r["volume"]),
                                                      "1m", DataSource.CSV_REPLAY))
        self.status.connected = False

    def latest_quote(self, symbol: str) -> Quote | None:
        return self._quotes.get(symbol)

    async def close(self) -> None:
        self._running = False


__all__ = ["CsvHistoricalProvider", "CsvReplayProvider", "read_candle_csv", "Clock"]
