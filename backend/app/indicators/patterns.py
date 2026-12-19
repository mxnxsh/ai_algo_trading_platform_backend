"""Candle patterns and support/resistance levels (causal)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def candle_features(df: pd.DataFrame) -> pd.DataFrame:
    o, h, low, c = df["open"], df["high"], df["low"], df["close"]
    rng = (h - low).replace(0, np.nan)
    body = (c - o).abs()
    out = pd.DataFrame(index=df.index)
    out["body_pct"] = body / rng
    out["close_pos"] = (c - low) / rng  # 1.0 = closed at high
    out["upper_wick"] = (h - np.maximum(o, c)) / rng
    out["lower_wick"] = (np.minimum(o, c) - low) / rng
    po, pc = o.shift(1), c.shift(1)
    out["bullish_engulfing"] = (c > o) & (pc < po) & (c >= po) & (o <= pc)
    out["bearish_engulfing"] = (c < o) & (pc > po) & (c <= po) & (o >= pc)
    out["hammer"] = (out["lower_wick"] >= 0.5) & (out["close_pos"] >= 0.6) & (out["body_pct"] <= 0.4)
    out["shooting_star"] = (out["upper_wick"] >= 0.5) & (out["close_pos"] <= 0.4) & (out["body_pct"] <= 0.4)
    out["bullish_confirmation"] = ((c > o) & (out["close_pos"] >= 0.6)) | out["bullish_engulfing"] | out["hammer"]
    out["bearish_confirmation"] = ((c < o) & (out["close_pos"] <= 0.4)) | out["bearish_engulfing"] | out["shooting_star"]
    return out.fillna({"body_pct": 0, "close_pos": 0.5, "upper_wick": 0, "lower_wick": 0})


def swing_levels(df: pd.DataFrame, lookback: int = 30, left: int = 3, right: int = 3) -> tuple[float | None, float | None]:
    """Nearest support below and resistance above the last close, from confirmed pivots only.

    A pivot at i is confirmed only after `right` more bars, so it never uses future data relative
    to the last bar of `df`.
    """
    if len(df) < left + right + 1:
        return None, None
    w = df.iloc[-lookback:]
    highs, lows = w["high"].to_numpy(), w["low"].to_numpy()
    last = float(w["close"].iloc[-1])
    res_levels, sup_levels = [], []
    for i in range(left, len(w) - right):
        if highs[i] == highs[i - left:i + right + 1].max():
            res_levels.append(highs[i])
        if lows[i] == lows[i - left:i + right + 1].min():
            sup_levels.append(lows[i])
    sup = max([x for x in sup_levels if x < last], default=None)
    res = min([x for x in res_levels if x > last], default=None)
    return (float(sup) if sup is not None else None, float(res) if res is not None else None)
