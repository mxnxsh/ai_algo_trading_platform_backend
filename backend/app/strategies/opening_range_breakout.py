"""Opening Range Breakout (EXPERIMENTAL, disabled by default).

Opening range = high/low of the first `range_minutes` after 09:15 IST. LONG when a completed 1m bar
closes above the range high with volume and above VWAP, inside the entry window. SHORT mirrors.
Only the first breakout per side per day is taken.
"""
from __future__ import annotations

import pandas as pd
from pydantic import BaseModel, Field

from app.strategies.base import ConditionResult, Strategy, StrategyEvaluation, base_features, round_tick


class OrbParams(BaseModel):
    range_minutes: int = Field(15, ge=5, le=60)
    entry_window_end_minute: int = Field(11 * 60, ge=9 * 60 + 30, le=15 * 60)  # IST minutes of day
    min_rel_volume: float = 1.5
    stop_atr_mult: float = 1.0
    min_stop_pct: float = 0.25
    target_rr: float = 3.0
    trailing_enabled: bool = False
    breakeven_at_r: float = 1.0
    trail_atr_mult: float = 1.0


class OpeningRangeBreakoutStrategy(Strategy):
    code = "ORB"
    params_model = OrbParams

    def prepare(self, df_1m: pd.DataFrame) -> pd.DataFrame:
        p: OrbParams = self.params
        f = base_features(df_1m)
        ist = f.index.tz_convert("Asia/Kolkata")
        mins = ist.hour * 60 + ist.minute
        day = pd.Series(ist.date, index=f.index)
        in_range = (mins >= 555) & (mins < 555 + p.range_minutes)
        rh = f["high"].where(in_range).groupby(day.values).transform("max")
        rl = f["low"].where(in_range).groupby(day.values).transform("min")
        after = mins >= 555 + p.range_minutes
        f["or_high"] = rh.where(after)
        f["or_low"] = rl.where(after)
        f["minute_of_day"] = mins
        brk_up = (f["close"] > f["or_high"]) & after
        brk_dn = (f["close"] < f["or_low"]) & after
        f["first_up"] = brk_up & (brk_up.astype(int).groupby(day.values).cumsum() == 1)
        f["first_dn"] = brk_dn & (brk_dn.astype(int).groupby(day.values).cumsum() == 1)
        return f

    def evaluate_row(self, symbol, feats, i, tick_size=0.05, allow_short=True) -> StrategyEvaluation:
        p: OrbParams = self.params
        r = feats.iloc[i]
        ts = feats.index[i]
        close, a = float(r["close"]), r["atr14"]
        warm = not pd.isna(a) and not pd.isna(r["or_high"])
        win = bool(r["minute_of_day"] < p.entry_window_end_minute)
        rel_ok = bool(r["rel_volume"] >= p.min_rel_volume) if not pd.isna(r["rel_volume"]) else False
        longs = [ConditionResult("warmup", warm), ConditionResult("entry_window", win),
                 ConditionResult("first_breakout_up", bool(r["first_up"])), ConditionResult("volume", rel_ok),
                 ConditionResult("above_vwap", bool(close > r["vwap"]))]
        shorts = [ConditionResult("warmup", warm), ConditionResult("short_allowed", allow_short),
                  ConditionResult("entry_window", win), ConditionResult("first_breakout_down", bool(r["first_dn"])),
                  ConditionResult("volume", rel_ok), ConditionResult("below_vwap", bool(close < r["vwap"]))]
        side = "LONG" if all(c.passed for c in longs) else "SHORT" if all(c.passed for c in shorts) else None
        stop = target = None
        if side:
            a = float(a)
            if side == "LONG":
                stop = round_tick(min(close - p.stop_atr_mult * a, close * (1 - p.min_stop_pct / 100)), tick_size, "down")
                target = round_tick(close + p.target_rr * (close - stop), tick_size, "up")
            else:
                stop = round_tick(max(close + p.stop_atr_mult * a, close * (1 + p.min_stop_pct / 100)), tick_size, "up")
                target = round_tick(close - p.target_rr * (stop - close), tick_size, "down")
        feats_out = {k: (None if pd.isna(r[k]) else float(r[k])) for k in
                     ("close", "vwap", "ema9", "ema21", "rsi14", "atr14", "atr_pct", "rel_volume", "or_high", "or_low")}
        feats_out["trend_5m"] = r.get("trend_5m", "NONE")
        return StrategyEvaluation(symbol, ts.to_pydatetime(), (ts + pd.Timedelta(minutes=1)).to_pydatetime(), side,
                                  close, stop, target, None if pd.isna(r["atr14"]) else float(r["atr14"]),
                                  longs, shorts, feats_out)

    def signal_mask(self, feats: pd.DataFrame, allow_short: bool = True) -> pd.Series:
        p: OrbParams = self.params
        win = feats["minute_of_day"] < p.entry_window_end_minute
        rel = feats["rel_volume"] >= p.min_rel_volume
        long_ = feats["first_up"] & win & rel & (feats["close"] > feats["vwap"])
        short_ = feats["first_dn"] & win & rel & (feats["close"] < feats["vwap"])
        if not allow_short:
            short_ = short_ & False
        return ((long_ | short_) & feats["atr14"].notna() & feats["or_high"].notna()).fillna(False).astype(bool)
