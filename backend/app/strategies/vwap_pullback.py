"""VWAP Pullback scalping strategy.

LONG (each condition can be switched off, but at least four must stay on, including trend alignment):
  price above VWAP · EMA fast above EMA slow · latest completed 5m bar trend up (same session) ·
  pullback: within the last N bars the low came within tol*ATR of EMA fast/slow, no close below
  EMA slow - tol*ATR, and close back above EMA fast · bullish confirmation candle ·
  relative volume >= threshold · RSI in [rsi_long_min, rsi_long_max]
SHORT is the mirror image. Market/news/volatility conditions are evaluated by the agents.
"""
from __future__ import annotations

from typing import ClassVar

from pydantic import Field, model_validator

from app.strategies.base import CommonStrategyParams, Strategy, on


class VwapPullbackParams(CommonStrategyParams):
    pullback_lookback: int = Field(3, ge=1, le=10)
    pullback_tolerance_atr: float = Field(0.25, ge=0, le=2)
    rsi_long_min: float = Field(50, ge=0, le=100)
    rsi_long_max: float = Field(70, ge=0, le=100)
    rsi_short_min: float = Field(30, ge=0, le=100)
    rsi_short_max: float = Field(50, ge=0, le=100)
    require_vwap: bool = True
    require_ema_alignment: bool = True
    require_5m_confirmation: bool = True
    require_pullback: bool = True
    require_confirmation_candle: bool = True
    require_volume: bool = True
    require_rsi: bool = True

    @model_validator(mode="after")
    def _c(self):
        if self.rsi_long_min >= self.rsi_long_max or self.rsi_short_min >= self.rsi_short_max:
            raise ValueError("RSI bands need min < max")
        flags = [self.require_vwap, self.require_ema_alignment, self.require_5m_confirmation, self.require_pullback,
                 self.require_confirmation_candle, self.require_volume, self.require_rsi]
        if not (self.require_vwap or self.require_ema_alignment or self.require_5m_confirmation):
            raise ValueError("at least one trend condition (VWAP, EMA alignment or 5m confirmation) must stay enabled")
        if sum(flags) < 4:
            raise ValueError("at least 4 of the 7 entry conditions must stay enabled")
        return self


class VwapPullbackStrategy(Strategy):
    strategy_type = "VWAP_PULLBACK"
    label = "VWAP Pullback Scalping"
    description = "Trend-aligned pullback to the fast/slow EMA above (below) VWAP with 5-minute confirmation."
    params_model = VwapPullbackParams
    required_agents: ClassVar[set[str]] = {"market", "technical", "news", "volatility", "risk", "decision", "monitoring"}
    condition_values: ClassVar[dict[str, str]] = {
        "price_above_vwap": "vwap", "price_below_vwap": "vwap", "trend_5m_bullish": "trend_5m",
        "trend_5m_bearish": "trend_5m", "bullish_confirmation": "close_pos", "bearish_confirmation": "close_pos",
        "sufficient_volume": "rel_volume", "rsi_momentum": "rsi", "ema_fast_above_slow": "ema_spread",
        "ema_fast_below_slow": "ema_spread"}

    def add_features(self, f):
        p: VwapPullbackParams = self.params
        f["ema_spread"] = f["ema_fast"] - f["ema_slow"]
        tol = p.pullback_tolerance_atr * f["atr"]
        n = p.pullback_lookback
        touch_long = (f["low"] <= f["ema_fast"] + tol) | (f["low"] <= f["ema_slow"] + tol)
        touch_short = (f["high"] >= f["ema_fast"] - tol) | (f["high"] >= f["ema_slow"] - tol)
        held_long = f["close"] >= f["ema_slow"] - tol
        held_short = f["close"] <= f["ema_slow"] + tol
        f["pullback_long"] = (touch_long.astype(float).rolling(n, min_periods=1).max() > 0) & \
            (held_long.astype(float).rolling(n, min_periods=1).min() > 0) & (f["close"] > f["ema_fast"])
        f["pullback_short"] = (touch_short.astype(float).rolling(n, min_periods=1).max() > 0) & \
            (held_short.astype(float).rolling(n, min_periods=1).min() > 0) & (f["close"] < f["ema_fast"])
        return f

    def conditions(self, f):
        p: VwapPullbackParams = self.params
        L = {
            "price_above_vwap": on(p.require_vwap, f["close"] > f["vwap"]),
            "ema_fast_above_slow": on(p.require_ema_alignment, f["ema_fast"] > f["ema_slow"]),
            "trend_5m_bullish": on(p.require_5m_confirmation, f["trend_5m"] == "UP"),
            "pullback_to_ema": on(p.require_pullback, f["pullback_long"]),
            "bullish_confirmation": on(p.require_confirmation_candle, f["bullish_confirmation"]),
            "sufficient_volume": on(p.require_volume, f["rel_volume"] >= p.min_rel_volume),
            "rsi_momentum": on(p.require_rsi, f["rsi"].between(p.rsi_long_min, p.rsi_long_max)),
        }
        S = {
            "price_below_vwap": on(p.require_vwap, f["close"] < f["vwap"]),
            "ema_fast_below_slow": on(p.require_ema_alignment, f["ema_fast"] < f["ema_slow"]),
            "trend_5m_bearish": on(p.require_5m_confirmation, f["trend_5m"] == "DOWN"),
            "pullback_to_ema": on(p.require_pullback, f["pullback_short"]),
            "bearish_confirmation": on(p.require_confirmation_candle, f["bearish_confirmation"]),
            "sufficient_volume": on(p.require_volume, f["rel_volume"] >= p.min_rel_volume),
            "rsi_momentum": on(p.require_rsi, f["rsi"].between(p.rsi_short_min, p.rsi_short_max)),
        }
        return L, S
