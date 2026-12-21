"""Opening Range Breakout (EXPERIMENTAL, disabled by default).

Opening range = high/low of the first `range_minutes` after 09:15 IST. LONG when a completed 1m bar
closes above the range high with volume and on the right side of VWAP. Only the first breakout per
side per day is taken. SHORT mirrors.
"""
from __future__ import annotations

from datetime import time
from typing import ClassVar, Literal

from pydantic import Field

from app.strategies.base import CommonStrategyParams, Strategy, on


class OrbParams(CommonStrategyParams):
    range_minutes: int = Field(15, ge=5, le=60)
    entry_start: time = time(9, 30)
    entry_end: time = time(11, 0)
    min_rel_volume: float = Field(1.5, ge=0, le=20)
    stop_method: Literal["atr", "atr_or_swing", "percent"] = "atr"
    require_vwap_side: bool = True
    use_trailing_stop: bool = False


class OpeningRangeBreakoutStrategy(Strategy):
    strategy_type = "ORB"
    label = "Opening Range Breakout (experimental)"
    description = "First breakout of the opening range with volume. Disabled until tested independently."
    params_model = OrbParams
    experimental = True
    required_agents: ClassVar[set[str]] = {"technical", "volatility", "risk", "decision", "monitoring"}
    condition_values: ClassVar[dict[str, str]] = {"first_breakout_up": "or_high", "first_breakout_down": "or_low",
                                                  "volume": "rel_volume", "above_vwap": "vwap", "below_vwap": "vwap"}

    def add_features(self, f):
        p: OrbParams = self.params
        ist = f.index.tz_convert("Asia/Kolkata")
        mins = ist.hour * 60 + ist.minute
        day = ist.date
        in_range = (mins >= 555) & (mins < 555 + p.range_minutes)
        rh = f["high"].where(in_range).groupby(day).transform("max")
        rl = f["low"].where(in_range).groupby(day).transform("min")
        after = mins >= 555 + p.range_minutes
        f["or_high"] = rh.where(after)
        f["or_low"] = rl.where(after)
        brk_up = (f["close"] > f["or_high"]) & after
        brk_dn = (f["close"] < f["or_low"]) & after
        f["first_up"] = brk_up & (brk_up.astype(int).groupby(day).cumsum() == 1)
        f["first_dn"] = brk_dn & (brk_dn.astype(int).groupby(day).cumsum() == 1)
        return f

    def conditions(self, f):
        p: OrbParams = self.params
        vol = f["rel_volume"] >= p.min_rel_volume
        L = {"range_ready": f["or_high"].notna(), "first_breakout_up": f["first_up"], "volume": vol,
             "above_vwap": on(p.require_vwap_side, f["close"] > f["vwap"])}
        S = {"range_ready": f["or_low"].notna(), "first_breakout_down": f["first_dn"], "volume": vol,
             "below_vwap": on(p.require_vwap_side, f["close"] < f["vwap"])}
        return L, S
