"""Tick → 1m candle aggregation and 1m → 5m resampling (look-ahead safe)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd

from app.market_data.base import Candle, DataSource, Tick


def floor_minute(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


@dataclass
class _Building:
    start: datetime
    o: float
    h: float
    low: float
    c: float
    v: int
    source: DataSource


class CandleAggregator:
    """Builds 1-minute bars from ticks. Emits a bar only once its minute has fully elapsed."""

    def __init__(self) -> None:
        self._bars: dict[str, _Building] = {}
        self._last_cum: dict[str, int] = {}
        self._last_emitted: dict[str, datetime] = {}
        self.late_ticks = 0
        self.duplicate_bars = 0

    def on_tick(self, t: Tick) -> list[Candle]:
        out: list[Candle] = []
        minute = floor_minute(t.ts)
        last = self._last_emitted.get(t.symbol)
        if last is not None and minute <= last:
            self.late_ticks += 1  # tick for an already-closed bar: drop, never rewrite history
            return out
        vol = t.volume
        if t.cum_volume is not None:
            prev = self._last_cum.get(t.symbol)
            vol = max(0, t.cum_volume - prev) if prev is not None else 0
            self._last_cum[t.symbol] = t.cum_volume
        b = self._bars.get(t.symbol)
        if b is not None and minute > b.start:
            out.append(self._emit(t.symbol, b))
            b = None
        if b is None:
            self._bars[t.symbol] = _Building(minute, t.ltp, t.ltp, t.ltp, t.ltp, vol, t.source)
        else:
            b.h = max(b.h, t.ltp)
            b.low = min(b.low, t.ltp)
            b.c = t.ltp
            b.v += vol
        return out

    def flush_until(self, now: datetime) -> list[Candle]:
        """Close every bar whose minute ended at or before `now`."""
        out = []
        for sym, b in list(self._bars.items()):
            if b.start + timedelta(minutes=1) <= now:
                out.append(self._emit(sym, b))
        return out

    def _emit(self, sym: str, b: _Building) -> Candle:
        self._bars.pop(sym, None)
        self._last_emitted[sym] = b.start
        return Candle(sym, b.start, b.o, b.h, b.low, b.c, int(b.v), "1m", b.source)


def candles_to_df(candles: list[Candle]) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"],
                            index=pd.DatetimeIndex([], tz="UTC"))
    df = pd.DataFrame(
        {"open": [c.open for c in candles], "high": [c.high for c in candles], "low": [c.low for c in candles],
         "close": [c.close for c in candles], "volume": [c.volume for c in candles]},
        index=pd.DatetimeIndex([c.ts for c in candles]),
    )
    return df[~df.index.duplicated(keep="last")].sort_index()


def resample_5m(df_1m: pd.DataFrame) -> pd.DataFrame:
    """5-minute bars aligned to the 09:15 IST session grid.

    Adds `available_at` = bar start + 5 minutes: the earliest time the bar is complete. Consumers
    must only use a 5m bar when available_at <= the 1m bar's close time.
    Partial 5m bars (fewer than 5 one-minute bars) are kept but flagged with `n_bars`.
    """
    if df_1m.empty:
        out = pd.DataFrame(columns=["open", "high", "low", "close", "volume", "n_bars", "available_at"])
        out.index = pd.DatetimeIndex([], tz="UTC")
        return out
    ist = df_1m.tz_convert("Asia/Kolkata")
    # NSE grid starts 09:15 -> offset 15 min from the hour; origin anchored per day
    g = ist.resample("5min", origin="start_day", offset="15min", label="left", closed="left")
    out = pd.DataFrame({
        "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
        "close": g["close"].last(), "volume": g["volume"].sum(), "n_bars": g["close"].count(),
    }).dropna(subset=["close"])
    out = out[out["n_bars"] > 0]
    out.index = out.index.tz_convert("UTC")
    out["available_at"] = out.index + pd.Timedelta(minutes=5)
    return out
