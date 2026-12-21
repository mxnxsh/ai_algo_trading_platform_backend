"""Strategy framework. Strategies are vectorised, causal and deterministic.

Each strategy declares its entry conditions as boolean Series (one per condition, per side). The
fast pre-filter (`signal_mask`) and the per-bar explanation (`evaluate_row`) read the same columns,
so they can never disagree. Stops and targets use the shared, configurable methods below.
"""
from __future__ import annotations

import abc
import math
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import ClassVar, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class CommonStrategyParams(BaseModel):
    """Parameters shared by every strategy type (all editable from the dashboard)."""

    model_config = ConfigDict(extra="forbid")
    # indicators
    ema_fast: int = Field(9, ge=2, le=100)
    ema_slow: int = Field(21, ge=3, le=300)
    rsi_period: int = Field(14, ge=2, le=100)
    atr_period: int = Field(14, ge=2, le=100)
    volume_period: int = Field(20, ge=2, le=200)
    min_rel_volume: float = Field(1.2, ge=0, le=20)
    # time window (intersected with the system trading session)
    entry_start: time = time(9, 30)
    entry_end: time = time(14, 45)
    # reward/risk (effective minimum = max(this, risk.min_reward_risk))
    min_reward_risk: float = Field(2.0, ge=1.0, le=10)
    # stop-loss
    stop_method: Literal["atr", "atr_or_swing", "percent"] = "atr_or_swing"
    stop_atr_mult: float = Field(1.0, gt=0, le=5)
    max_stop_atr: float = Field(3.0, gt=0, le=10)
    stop_pct: float = Field(0.4, gt=0, le=5, description="used when stop_method = percent")
    min_stop_pct: float = Field(0.25, ge=0, le=5)
    swing_lookback: int = Field(3, ge=1, le=30)
    # target
    target_method: Literal["rr_multiple", "atr_multiple"] = "rr_multiple"
    target_rr: float = Field(3.0, ge=1.0, le=10)
    target_atr_mult: float = Field(3.0, gt=0, le=20)
    # exits
    use_trailing_stop: bool = True
    exit_on_opposite_signal: bool = True

    @model_validator(mode="after")
    def _common(self):
        if self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be shorter than ema_slow")
        if self.entry_start >= self.entry_end:
            raise ValueError("entry_start must be before entry_end")
        if self.entry_start < time(9, 15) or self.entry_end > time(15, 30):
            raise ValueError("entry window must lie inside 09:15-15:30 IST")
        if self.target_method == "rr_multiple" and self.target_rr < self.min_reward_risk:
            raise ValueError("target_rr must be at least min_reward_risk (costs only reduce net R:R)")
        if self.stop_method != "percent" and self.max_stop_atr < self.stop_atr_mult:
            raise ValueError("max_stop_atr must be >= stop_atr_mult")
        return self


class Strategy(abc.ABC):
    strategy_type: ClassVar[str] = ""
    label: ClassVar[str] = ""
    description: ClassVar[str] = ""
    params_model: ClassVar[type[CommonStrategyParams]]
    required_agents: ClassVar[set[str]] = {"technical", "risk", "decision", "monitoring"}
    experimental: ClassVar[bool] = False

    def __init__(self, params: dict | None = None, version: int = 1, code: str | None = None):
        self.params = self.params_model(**(params or {}))
        self.version = version
        self.code = code or self.strategy_type

    # ---- to implement
    @abc.abstractmethod
    def conditions(self, f: pd.DataFrame) -> tuple[dict[str, pd.Series], dict[str, pd.Series]]:
        """Return (long_conditions, short_conditions) as ordered dicts of boolean Series."""

    condition_values: ClassVar[dict[str, str]] = {}   # condition name -> feature column shown as its value

    def add_features(self, f: pd.DataFrame) -> pd.DataFrame:
        return f

    # ---- framework
    @property
    def warmup_bars(self) -> int:
        p = self.params
        return max(p.ema_slow, p.rsi_period + 1, p.atr_period, p.volume_period + 1) + 5

    def prepare(self, df_1m: pd.DataFrame) -> pd.DataFrame:
        p = self.params
        f = base_features(df_1m, p)
        f = self.add_features(f)
        f["swing_low"] = f["low"].rolling(p.swing_lookback, min_periods=1).min()
        f["swing_high"] = f["high"].rolling(p.swing_lookback, min_periods=1).max()
        n = np.arange(len(f))
        warm = pd.Series((n >= self.warmup_bars), index=f.index) & f["atr"].notna() & f["ema_slow"].notna() & f["rsi"].notna()
        mins = f.index.tz_convert("Asia/Kolkata")
        mod = pd.Series(mins.hour * 60 + mins.minute, index=f.index)
        a = p.entry_start.hour * 60 + p.entry_start.minute
        b = p.entry_end.hour * 60 + p.entry_end.minute
        # signal is knowable at bar close (start + 1 min)
        in_window = ((mod + 1) >= a) & ((mod + 1) <= b)
        longs, shorts = self.conditions(f)
        L = {"warmup": warm, "entry_window": in_window, **longs}
        S = {"warmup": warm, "entry_window": in_window, **shorts}
        for k, s in L.items():
            f[f"L__{k}"] = s.fillna(False).astype(bool)
        for k, s in S.items():
            f[f"S__{k}"] = s.fillna(False).astype(bool)
        f["_long_all"] = np.logical_and.reduce([f[f"L__{k}"].to_numpy() for k in L])
        f["_short_all"] = np.logical_and.reduce([f[f"S__{k}"].to_numpy() for k in S])
        f.attrs["long_names"], f.attrs["short_names"] = list(L), list(S)
        return f

    def signal_mask(self, feats: pd.DataFrame, allow_short: bool = True) -> pd.Series:
        m = feats["_long_all"].astype(bool)
        if allow_short:
            m = m | feats["_short_all"].astype(bool)
        return m

    def levels(self, side: str, close: float, atr_v: float, swing_low: float, swing_high: float,
               tick: float) -> tuple[float, float] | None:
        p = self.params
        sign = 1 if side == "LONG" else -1
        if p.stop_method == "percent":
            dist = close * p.stop_pct / 100
        else:
            dist = p.stop_atr_mult * atr_v
            if p.stop_method == "atr_or_swing":
                swing = (close - (swing_low - tick)) if side == "LONG" else ((swing_high + tick) - close)
                if swing > 0:
                    dist = max(dist, swing)
            dist = min(dist, p.max_stop_atr * atr_v)
        dist = max(dist, close * p.min_stop_pct / 100)
        stop = round_tick(close - sign * dist, tick, "down" if side == "LONG" else "up")
        risk = abs(close - stop)
        if risk < 2 * tick:
            return None
        tdist = p.target_rr * risk if p.target_method == "rr_multiple" else p.target_atr_mult * atr_v
        target = round_tick(close + sign * tdist, tick, "up" if side == "LONG" else "down")
        return stop, target

    def evaluate_row(self, symbol: str, feats: pd.DataFrame, i: int, tick_size: float = 0.05,
                     allow_short: bool = True) -> StrategyEvaluation:
        r = feats.iloc[i]
        ts = feats.index[i]

        def val(name):
            col = self.condition_values.get(name)
            if col is None or col not in feats.columns:
                return None
            x = r[col]
            if isinstance(x, str):
                return x
            return None if pd.isna(x) else round(float(x), 4)

        longs = [ConditionResult(k, bool(r[f"L__{k}"]), val(k)) for k in feats.attrs.get("long_names", [])]
        shorts = [ConditionResult(k, bool(r[f"S__{k}"]), val(k)) for k in feats.attrs.get("short_names", [])]
        shorts.insert(0, ConditionResult("short_allowed", allow_short, None))
        side = "LONG" if r["_long_all"] else "SHORT" if (r["_short_all"] and allow_short) else None
        stop = target = None
        atr_v = None if pd.isna(r["atr"]) else float(r["atr"])
        close = float(r["close"])
        if side and atr_v:
            lv = self.levels(side, close, atr_v, float(r["swing_low"]), float(r["swing_high"]), tick_size)
            if lv is None:
                side = None
            else:
                stop, target = lv
        feats_out = {}
        for k in ("open", "high", "low", "close", "volume", "ema_fast", "ema_slow", "vwap", "rsi", "atr", "atr_pct",
                  "vol_sma", "rel_volume"):
            x = r.get(k)
            feats_out[k] = None if x is None or pd.isna(x) else round(float(x), 4)
        feats_out["trend_5m"] = r.get("trend_5m", "NONE")
        return StrategyEvaluation(symbol, ts.to_pydatetime(), (ts + pd.Timedelta(minutes=1)).to_pydatetime(), side,
                                  close, stop, target, atr_v, longs, shorts, feats_out)


def base_features(df_1m: pd.DataFrame, p: CommonStrategyParams | None = None) -> pd.DataFrame:
    """1m indicators + candle features + latest *completed* 5m trend, merged look-ahead safe."""
    p = p or CommonStrategyParams()
    f = compute_indicators(df_1m, p.ema_fast, p.ema_slow, p.rsi_period, p.atr_period, p.volume_period)
    f = f.join(candle_features(df_1m))
    f["bar_close_ts"] = f.index + pd.Timedelta(minutes=1)
    m5 = resample_5m(df_1m[["open", "high", "low", "close", "volume"]])
    if m5.empty:
        for c in ("close_5m", "ema_fast_5m", "ema_slow_5m"):
            f[c] = np.nan
        f["trend_5m"] = "NONE"
        return f
    m5["ema_fast_5m"] = ema(m5["close"], p.ema_fast)
    m5["ema_slow_5m"] = ema(m5["close"], p.ema_slow)
    # Partial 5m bars at day end are excluded from trend (n_bars < 5)
    m5 = m5[m5["n_bars"] >= 5]
    m5 = m5.rename(columns={"close": "close_5m"})[["close_5m", "ema_fast_5m", "ema_slow_5m", "available_at"]]
    m5 = m5.sort_values("available_at")
    left = f.reset_index().rename(columns={"index": "ts"})
    left = left.rename(columns={left.columns[0]: "ts"}).sort_values("bar_close_ts")
    merged = pd.merge_asof(left, m5, left_on="bar_close_ts", right_on="available_at", direction="backward")
    merged = merged.set_index("ts").sort_index()
    # 5m trend must be from the same session
    same_day = (merged["available_at"].dt.tz_convert("Asia/Kolkata").dt.date
                == merged.index.tz_convert("Asia/Kolkata").date)
    for c in ("close_5m", "ema_fast_5m", "ema_slow_5m"):
        merged.loc[~same_day.fillna(False), c] = np.nan
    trend = pd.Series("NONE", index=merged.index, dtype=object)
    up = (merged["ema_fast_5m"] > merged["ema_slow_5m"]) & (merged["close_5m"] > merged["ema_slow_5m"])
    dn = (merged["ema_fast_5m"] < merged["ema_slow_5m"]) & (merged["close_5m"] < merged["ema_slow_5m"])
    trend[up.fillna(False).astype(bool)] = "UP"
    trend[dn.fillna(False).astype(bool)] = "DOWN"
    merged["trend_5m"] = trend
    merged.index.name = None
    return merged


def round_tick(price: float, tick: float, mode: str = "nearest") -> float:
    n = price / tick
    n = math.floor(n + 1e-9) if mode == "down" else math.ceil(n - 1e-9) if mode == "up" else round(n)
    return round(n * tick, 2)


def ist_minutes(ts: pd.Timestamp) -> int:
    t = ts.tz_convert("Asia/Kolkata")
    return t.hour * 60 + t.minute


def on(flag: bool, cond: pd.Series) -> pd.Series:
    """A disabled optional condition always passes (and is reported as passing)."""
    return cond if flag else pd.Series(True, index=cond.index)
