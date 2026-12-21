"""EMA Trend Following (new; disabled by default until backtested).

LONG: a fresh EMA fast/slow bullish cross within `cross_lookback` bars, EMA slow rising over
`slope_bars`, close above EMA fast, completed 5m trend up, RSI above `rsi_long_min`, volume ok.
SHORT mirrors. Uses the market and volatility agents; news is optional for this strategy.
"""
from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from app.strategies.base import CommonStrategyParams, Strategy, on


class EmaTrendParams(CommonStrategyParams):
    cross_lookback: int = Field(5, ge=1, le=30)
    slope_bars: int = Field(5, ge=1, le=60)
    rsi_long_min: float = Field(55, ge=0, le=100)
    rsi_short_max: float = Field(45, ge=0, le=100)
    require_5m_confirmation: bool = True
    require_volume: bool = True
    stop_method: Literal["atr", "atr_or_swing", "percent"] = "atr"
    stop_atr_mult: float = Field(1.5, gt=0, le=5)


class EmaTrendStrategy(Strategy):
    strategy_type = "EMA_TREND"
    label = "EMA Trend Following"
    description = "Fresh fast/slow EMA cross in the direction of a rising slow EMA and the 5-minute trend."
    params_model = EmaTrendParams
    experimental = True
    required_agents: ClassVar[set[str]] = {"market", "technical", "volatility", "risk", "decision", "monitoring"}
    condition_values: ClassVar[dict[str, str]] = {"rsi_momentum": "rsi", "sufficient_volume": "rel_volume",
                                                  "trend_5m_bullish": "trend_5m", "trend_5m_bearish": "trend_5m",
                                                  "slow_ema_rising": "ema_slope", "slow_ema_falling": "ema_slope"}

    def add_features(self, f):
        p: EmaTrendParams = self.params
        above = (f["ema_fast"] > f["ema_slow"]).astype(int)
        cross_up = (above.diff() == 1)
        cross_dn = (above.diff() == -1)
        f["recent_cross_up"] = cross_up.astype(float).rolling(p.cross_lookback, min_periods=1).max() > 0
        f["recent_cross_dn"] = cross_dn.astype(float).rolling(p.cross_lookback, min_periods=1).max() > 0
        f["ema_slope"] = f["ema_slow"] - f["ema_slow"].shift(p.slope_bars)
        return f

    def conditions(self, f):
        p: EmaTrendParams = self.params
        L = {"fresh_bullish_cross": f["recent_cross_up"] & (f["ema_fast"] > f["ema_slow"]),
             "slow_ema_rising": f["ema_slope"] > 0, "close_above_fast_ema": f["close"] > f["ema_fast"],
             "trend_5m_bullish": on(p.require_5m_confirmation, f["trend_5m"] == "UP"),
             "rsi_momentum": f["rsi"] >= p.rsi_long_min,
             "sufficient_volume": on(p.require_volume, f["rel_volume"] >= p.min_rel_volume)}
        S = {"fresh_bearish_cross": f["recent_cross_dn"] & (f["ema_fast"] < f["ema_slow"]),
             "slow_ema_falling": f["ema_slope"] < 0, "close_below_fast_ema": f["close"] < f["ema_fast"],
             "trend_5m_bearish": on(p.require_5m_confirmation, f["trend_5m"] == "DOWN"),
             "rsi_momentum": f["rsi"] <= p.rsi_short_max,
             "sufficient_volume": on(p.require_volume, f["rel_volume"] >= p.min_rel_volume)}
        return L, S
