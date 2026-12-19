"""Strategy interface. Strategies are vectorised, causal and deterministic."""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd
from pydantic import BaseModel

from app.indicators import candle_features, compute_indicators
from app.indicators.core import ema
from app.market_data.candles import resample_5m


@dataclass
class ConditionResult:
    name: str
    passed: bool
    value: float | str | None = None

    def to_dict(self) -> dict:
        return {"name": self.name, "passed": bool(self.passed), "value": self.value}


@dataclass
class StrategyEvaluation:
    symbol: str
    bar_ts: datetime            # 1m bar start (UTC)
    bar_close_ts: datetime      # time the signal became knowable
    side: str | None            # LONG, SHORT or None
    entry_ref: float
    stop: float | None
    target: float | None
    atr: float | None
    long_conditions: list[ConditionResult] = field(default_factory=list)
    short_conditions: list[ConditionResult] = field(default_factory=list)
    features: dict = field(default_factory=dict)

    @property
    def failed(self) -> list[str]:
        """Failed conditions of the closest side (empty when a signal fired)."""
        if self.side:
            return []
        best = max((self.long_conditions, self.short_conditions),
                   key=lambda cs: sum(c.passed for c in cs) / max(1, len(cs)))
        prefix = "long" if best is self.long_conditions else "short"
        return [f"{prefix}:{c.name}" for c in best if not c.passed]


class Strategy(abc.ABC):
    code: str = ""
    params_model: type[BaseModel]

    def __init__(self, params: dict | None = None, version: int = 1):
        self.params = self.params_model(**(params or {}))
        self.version = version

    @abc.abstractmethod
    def prepare(self, df_1m: pd.DataFrame) -> pd.DataFrame:
        """Return feature frame indexed like df_1m with boolean condition columns."""

    @abc.abstractmethod
    def evaluate_row(self, symbol: str, feats: pd.DataFrame, i: int, tick_size: float = 0.05,
                     allow_short: bool = True) -> StrategyEvaluation: ...

    @property
    def warmup_bars(self) -> int:
        return 30


def base_features(df_1m: pd.DataFrame) -> pd.DataFrame:
    """1m indicators + candle features + latest *completed* 5m trend, merged look-ahead safe."""
    f = compute_indicators(df_1m)
    f = f.join(candle_features(df_1m))
    f["bar_close_ts"] = f.index + pd.Timedelta(minutes=1)
    m5 = resample_5m(df_1m[["open", "high", "low", "close", "volume"]])
    if m5.empty:
        for c in ("close_5m", "ema9_5m", "ema21_5m", "trend_5m"):
            f[c] = pd.NA
        return f
    m5["ema9_5m"] = ema(m5["close"], 9)
    m5["ema21_5m"] = ema(m5["close"], 21)
    # Partial 5m bars at day end are excluded from trend (n_bars < 5)
    m5 = m5[m5["n_bars"] >= 5]
    m5 = m5.rename(columns={"close": "close_5m"})[["close_5m", "ema9_5m", "ema21_5m", "available_at"]]
    m5 = m5.sort_values("available_at")
    left = f.reset_index().rename(columns={"index": "ts"})
    left = left.rename(columns={left.columns[0]: "ts"}).sort_values("bar_close_ts")
    merged = pd.merge_asof(left, m5, left_on="bar_close_ts", right_on="available_at", direction="backward")
    merged = merged.set_index("ts").sort_index()
    # 5m trend must be from the same session
    same_day = (merged["available_at"].dt.tz_convert("Asia/Kolkata").dt.date
                == merged.index.tz_convert("Asia/Kolkata").date)
    for c in ("close_5m", "ema9_5m", "ema21_5m"):
        merged.loc[~same_day.fillna(False), c] = pd.NA
    trend = pd.Series("NONE", index=merged.index, dtype=object)
    up = (merged["ema9_5m"] > merged["ema21_5m"]) & (merged["close_5m"] > merged["ema21_5m"])
    dn = (merged["ema9_5m"] < merged["ema21_5m"]) & (merged["close_5m"] < merged["ema21_5m"])
    trend[up.fillna(False).astype(bool)] = "UP"
    trend[dn.fillna(False).astype(bool)] = "DOWN"
    merged["trend_5m"] = trend
    merged.index.name = None
    return merged


def round_tick(price: float, tick: float, mode: str = "nearest") -> float:
    import math

    n = price / tick
    n = math.floor(n + 1e-9) if mode == "down" else math.ceil(n - 1e-9) if mode == "up" else round(n)
    return round(n * tick, 2)


def ist_minutes(ts: pd.Timestamp) -> int:
    t = ts.tz_convert("Asia/Kolkata")
    return t.hour * 60 + t.minute
