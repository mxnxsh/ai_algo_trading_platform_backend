"""VWAP Pullback scalping strategy.

LONG (all must hold on the completed 1m signal bar):
  1 close > VWAP                      2 EMA9 > EMA21
  3 latest completed 5m bar: EMA9>EMA21 and close>EMA21 (same session)
  4 pullback: within the last N bars, low came within tol*ATR of EMA9 or EMA21, and no close
    below EMA21 - tol*ATR (trend held)
  5 bullish confirmation candle       6 relative volume >= min_rel_volume
  7 RSI in [rsi_long_min, rsi_long_max]
SHORT is the mirror image. Market/news/volatility conditions (8-10) are evaluated by agents.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from app.strategies.base import (
    ConditionResult,
    Strategy,
    StrategyEvaluation,
    base_features,
    round_tick,
)


class VwapPullbackParams(BaseModel):
    pullback_lookback: int = Field(3, ge=1, le=10)
    pullback_tolerance_atr: float = Field(0.25, ge=0, le=2)
    min_rel_volume: float = Field(1.2, ge=0)
    rsi_long_min: float = 50
    rsi_long_max: float = 70
    rsi_short_min: float = 30
    rsi_short_max: float = 50
    stop_mode: str = Field("atr_or_swing", pattern="^(atr|atr_or_swing)$")
    stop_atr_mult: float = Field(1.0, gt=0, le=5)
    max_stop_atr: float = Field(3.0, gt=0, le=10)
    # Floor on stop distance as % of price. With Rs 1,00,000, no leverage and 0.25% risk, a Rs 250 risk is
    # only usable when the stop is >= 0.25% away; tighter stops shrink size until fixed costs dominate R.
    min_stop_pct: float = Field(0.25, ge=0, le=5)
    target_rr: float = Field(3.0, ge=1.0, le=10)
    trailing_enabled: bool = True
    breakeven_at_r: float = Field(1.0, gt=0)
    trail_atr_mult: float = Field(1.0, gt=0)
    require_5m_confirmation: bool = True


class VwapPullbackStrategy(Strategy):
    code = "VWAP_PULLBACK"
    params_model = VwapPullbackParams

    def prepare(self, df_1m: pd.DataFrame) -> pd.DataFrame:
        p: VwapPullbackParams = self.params
        f = base_features(df_1m)
        tol = p.pullback_tolerance_atr * f["atr14"]
        n = p.pullback_lookback
        touch_long = (f["low"] <= f["ema9"] + tol) | (f["low"] <= f["ema21"] + tol)
        touch_short = (f["high"] >= f["ema9"] - tol) | (f["high"] >= f["ema21"] - tol)
        held_long = f["close"] >= f["ema21"] - tol
        held_short = f["close"] <= f["ema21"] + tol
        f["pullback_long"] = (touch_long.astype(float).rolling(n, min_periods=1).max() > 0) & \
            (held_long.astype(float).rolling(n, min_periods=1).min() > 0) & (f["close"] > f["ema9"])
        f["pullback_short"] = (touch_short.astype(float).rolling(n, min_periods=1).max() > 0) & \
            (held_short.astype(float).rolling(n, min_periods=1).min() > 0) & (f["close"] < f["ema9"])
        f["swing_low"] = f["low"].rolling(n, min_periods=1).min()
        f["swing_high"] = f["high"].rolling(n, min_periods=1).max()
        return f

    def evaluate_row(self, symbol: str, feats: pd.DataFrame, i: int, tick_size: float = 0.05,
                     allow_short: bool = True) -> StrategyEvaluation:
        p: VwapPullbackParams = self.params
        r = feats.iloc[i]
        ts = feats.index[i]
        close, atr_v = float(r["close"]), r["atr14"]
        warm = i >= self.warmup_bars and not pd.isna(atr_v) and not pd.isna(r["ema21"]) and not pd.isna(r["rsi14"])

        def v(x):
            return None if pd.isna(x) else round(float(x), 4)

        t5 = r.get("trend_5m", "NONE")
        rel = r["rel_volume"]
        longs = [
            ConditionResult("warmup", warm, i),
            ConditionResult("price_above_vwap", bool(close > r["vwap"]) if warm else False, v(r["vwap"])),
            ConditionResult("ema9_above_ema21", bool(r["ema9"] > r["ema21"]) if warm else False, v(r["ema9"] - r["ema21"]) if warm else None),
            ConditionResult("trend_5m_bullish", (t5 == "UP") or not p.require_5m_confirmation, t5),
            ConditionResult("pullback_to_ema", bool(r["pullback_long"]) if warm else False, None),
            ConditionResult("bullish_confirmation", bool(r["bullish_confirmation"]), v(r["close_pos"])),
            ConditionResult("sufficient_volume", bool(rel >= p.min_rel_volume) if not pd.isna(rel) else False, v(rel)),
            ConditionResult("rsi_momentum", bool(p.rsi_long_min <= r["rsi14"] <= p.rsi_long_max) if warm else False, v(r["rsi14"])),
        ]
        shorts = [
            ConditionResult("warmup", warm, i),
            ConditionResult("short_allowed", allow_short, None),
            ConditionResult("price_below_vwap", bool(close < r["vwap"]) if warm else False, v(r["vwap"])),
            ConditionResult("ema9_below_ema21", bool(r["ema9"] < r["ema21"]) if warm else False, v(r["ema9"] - r["ema21"]) if warm else None),
            ConditionResult("trend_5m_bearish", (t5 == "DOWN") or not p.require_5m_confirmation, t5),
            ConditionResult("pullback_to_ema", bool(r["pullback_short"]) if warm else False, None),
            ConditionResult("bearish_confirmation", bool(r["bearish_confirmation"]), v(r["close_pos"])),
            ConditionResult("sufficient_volume", bool(rel >= p.min_rel_volume) if not pd.isna(rel) else False, v(rel)),
            ConditionResult("rsi_momentum", bool(p.rsi_short_min <= r["rsi14"] <= p.rsi_short_max) if warm else False, v(r["rsi14"])),
        ]
        side = "LONG" if all(c.passed for c in longs) else "SHORT" if all(c.passed for c in shorts) else None
        stop = target = None
        if side and warm:
            a = float(atr_v)
            if side == "LONG":
                s = close - p.stop_atr_mult * a
                if p.stop_mode == "atr_or_swing":
                    s = min(s, float(r["swing_low"]) - tick_size)
                s = max(s, close - p.max_stop_atr * a)
                s = min(s, close * (1 - p.min_stop_pct / 100))
                stop = round_tick(s, tick_size, "down")
                target = round_tick(close + p.target_rr * (close - stop), tick_size, "up")
            else:
                s = close + p.stop_atr_mult * a
                if p.stop_mode == "atr_or_swing":
                    s = max(s, float(r["swing_high"]) + tick_size)
                s = min(s, close + p.max_stop_atr * a)
                s = max(s, close * (1 + p.min_stop_pct / 100))
                stop = round_tick(s, tick_size, "up")
                target = round_tick(close - p.target_rr * (stop - close), tick_size, "down")
            if abs(close - stop) < 2 * tick_size:
                side, stop, target = None, None, None
        feats_out = {k: v(r[k]) for k in ("open", "high", "low", "close", "volume", "ema9", "ema21", "vwap",
                                           "rsi14", "atr14", "atr_pct", "vol_sma20", "rel_volume")}
        feats_out["trend_5m"] = t5
        return StrategyEvaluation(symbol, ts.to_pydatetime(), (ts + pd.Timedelta(minutes=1)).to_pydatetime(), side,
                                  close, stop, target, None if pd.isna(atr_v) else float(atr_v), longs, shorts,
                                  feats_out)

    def signal_mask(self, feats: pd.DataFrame, allow_short: bool = True) -> pd.Series:
        """Vectorised pre-filter (exactly the same conditions) used to skip non-candidate bars fast."""
        p: VwapPullbackParams = self.params
        idx = np.arange(len(feats))
        warm = (idx >= self.warmup_bars) & feats["atr14"].notna() & feats["ema21"].notna() & feats["rsi14"].notna()
        t5 = feats["trend_5m"]
        long_ = warm & (feats["close"] > feats["vwap"]) & (feats["ema9"] > feats["ema21"]) & \
            ((t5 == "UP") | (not p.require_5m_confirmation)) & feats["pullback_long"] & feats["bullish_confirmation"] & \
            (feats["rel_volume"] >= p.min_rel_volume) & feats["rsi14"].between(p.rsi_long_min, p.rsi_long_max)
        short_ = warm & (feats["close"] < feats["vwap"]) & (feats["ema9"] < feats["ema21"]) & \
            ((t5 == "DOWN") | (not p.require_5m_confirmation)) & feats["pullback_short"] & feats["bearish_confirmation"] & \
            (feats["rel_volume"] >= p.min_rel_volume) & feats["rsi14"].between(p.rsi_short_min, p.rsi_short_max)
        if not allow_short:
            short_ = short_ & False
        return (long_ | short_).fillna(False).astype(bool)
