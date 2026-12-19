"""Technical indicators (pure pandas/NumPy). All are causal: value at t uses data <= t only."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _seeded_ewm(vals: np.ndarray, period: int, alpha: float) -> np.ndarray:
    """y[p-1] = mean(x[:p]); y[t] = alpha*x[t] + (1-alpha)*y[t-1]. Implemented with pandas ewm (C speed)."""
    res = np.full(len(vals), np.nan)
    if len(vals) < period:
        return res
    seeded = vals[period - 1:].astype(float).copy()
    seeded[0] = np.nanmean(vals[:period])
    res[period - 1:] = pd.Series(seeded).ewm(alpha=alpha, adjust=False).mean().to_numpy()
    return res


def ema(s: pd.Series, period: int) -> pd.Series:
    """Exponential moving average, alpha = 2/(n+1), seeded with the SMA of the first n values."""
    return pd.Series(_seeded_ewm(s.astype(float).to_numpy(), period, 2.0 / (period + 1)), index=s.index)


def sma(s: pd.Series, period: int) -> pd.Series:
    return s.astype(float).rolling(period, min_periods=period).mean()


def _wilder(values: np.ndarray, period: int) -> np.ndarray:
    return _seeded_ewm(values, period, 1.0 / period)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder RSI. First value at index `period` (needs period changes)."""
    c = close.astype(float).to_numpy()
    out = np.full(len(c), np.nan)
    if len(c) <= period:
        return pd.Series(out, index=close.index)
    d = np.diff(c)
    gain, loss = np.clip(d, 0, None), np.clip(-d, 0, None)
    ag, al = _wilder(gain, period), _wilder(loss, period)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = ag / al
        r = 100 - 100 / (1 + rs)
    r = np.where((al == 0) & (ag > 0), 100.0, r)
    r = np.where((al == 0) & (ag == 0), 50.0, r)
    out[1:] = r
    return pd.Series(out, index=close.index)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()],
                   axis=1).max(axis=1)
    tr.iloc[0] = df["high"].iloc[0] - df["low"].iloc[0]
    return tr


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return pd.Series(_wilder(true_range(df).to_numpy(dtype=float), period), index=df.index)


def session_keys(index: pd.DatetimeIndex) -> np.ndarray:
    return np.asarray(index.tz_convert("Asia/Kolkata").date)


def vwap(df: pd.DataFrame) -> pd.Series:
    """Session VWAP using typical price, reset each IST trading day."""
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = tp * df["volume"]
    keys = session_keys(df.index)
    cum_pv = pv.groupby(keys).cumsum()
    cum_v = df["volume"].groupby(keys).cumsum()
    out = cum_pv / cum_v.replace(0, np.nan)
    # zero-volume series (indices): fall back to cumulative mean of typical price
    if df["volume"].sum() == 0:
        out = tp.groupby(keys).expanding().mean().reset_index(level=0, drop=True)
    return out


def relative_volume(volume: pd.Series, period: int = 20) -> pd.Series:
    """Current bar volume / SMA of the PREVIOUS `period` bars (excludes current bar)."""
    base = volume.astype(float).shift(1).rolling(period, min_periods=period).mean()
    return volume / base.replace(0, np.nan)


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Return a copy with ema9, ema21, vwap, rsi14, atr14, vol_sma20, rel_volume, atr_pct."""
    out = df.copy()
    if out.empty:
        for c in ("ema9", "ema21", "vwap", "rsi14", "atr14", "vol_sma20", "rel_volume", "atr_pct"):
            out[c] = pd.Series(dtype=float)
        return out
    out["ema9"] = ema(out["close"], 9)
    out["ema21"] = ema(out["close"], 21)
    out["vwap"] = vwap(out)
    out["rsi14"] = rsi(out["close"], 14)
    out["atr14"] = atr(out, 14)
    out["vol_sma20"] = sma(out["volume"], 20)
    out["rel_volume"] = relative_volume(out["volume"], 20)
    out["atr_pct"] = out["atr14"] / out["close"] * 100
    return out
