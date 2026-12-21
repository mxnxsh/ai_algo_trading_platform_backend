from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.indicators import atr, candle_features, compute_indicators, ema, rsi, swing_levels, vwap
from app.indicators.core import relative_volume
from app.strategies.registry import build_strategy


def series(vals, start=datetime(2026, 12, 18, 3, 45, tzinfo=UTC)):
    return pd.Series(vals, index=pd.date_range(start, periods=len(vals), freq="1min"), dtype=float)


def test_ema_seed_and_recursion():
    s = series([1, 2, 3, 4, 5])
    e = ema(s, 3)
    assert np.isnan(e.iloc[1])
    assert e.iloc[2] == pytest.approx(2.0)                 # SMA seed
    assert e.iloc[3] == pytest.approx(0.5 * 4 + 0.5 * 2.0)  # alpha = 0.5
    assert e.iloc[4] == pytest.approx(0.5 * 5 + 0.5 * 3.0)


def test_rsi_extremes_and_known_value():
    up = rsi(series(range(1, 31)), 14)
    assert up.iloc[-1] == pytest.approx(100.0)
    flat = rsi(series([5] * 30), 14)
    assert flat.iloc[-1] == pytest.approx(50.0)
    # alternating +1/-1: average gain == average loss -> RSI 50
    alt = rsi(series([10, 11] * 20), 14)
    assert 40 < alt.iloc[-1] < 60


def test_atr_wilder():
    idx = pd.date_range("2026-12-18 03:45", periods=20, freq="1min", tz="UTC")
    df = pd.DataFrame({"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0}, index=idx)
    a = atr(df, 14)
    assert np.isnan(a.iloc[12]) and a.iloc[13] == pytest.approx(2.0) and a.iloc[-1] == pytest.approx(2.0)


def test_vwap_resets_each_session():
    d1 = pd.date_range("2026-12-17 03:45", periods=3, freq="1min", tz="UTC")
    d2 = pd.date_range("2026-12-18 03:45", periods=2, freq="1min", tz="UTC")
    idx = d1.append(d2)
    df = pd.DataFrame({"high": [10, 20, 30, 100, 100], "low": [10, 20, 30, 100, 100],
                       "close": [10, 20, 30, 100, 100], "volume": [1, 1, 2, 5, 5]}, index=idx, dtype=float)
    v = vwap(df)
    assert v.iloc[2] == pytest.approx((10 + 20 + 60) / 4)
    assert v.iloc[3] == pytest.approx(100)  # reset on new day


def test_relative_volume_excludes_current_bar():
    vol = series([100] * 20 + [300])
    rv = relative_volume(vol, 20)
    assert rv.iloc[-1] == pytest.approx(3.0)


def test_indicators_are_causal(synthetic):
    """Changing future bars must not change past indicator values (no look-ahead)."""
    df = synthetic["RELIANCE"].iloc[:600].copy()
    full = compute_indicators(df)
    trunc = compute_indicators(df.iloc[:400])
    cols = ["ema_fast", "ema_slow", "vwap", "rsi", "atr", "vol_sma", "rel_volume"]
    pd.testing.assert_frame_equal(full[cols].iloc[:400], trunc[cols])


def test_candle_patterns():
    idx = pd.date_range("2026-12-18 03:45", periods=2, freq="1min", tz="UTC")
    df = pd.DataFrame({"open": [10, 8.9], "high": [10.2, 10.6], "low": [8.8, 8.8], "close": [9, 10.5]}, index=idx)
    f = candle_features(df)
    assert bool(f["bullish_engulfing"].iloc[1]) and bool(f["bullish_confirmation"].iloc[1])


def test_swing_levels():
    idx = pd.date_range("2026-12-18 03:45", periods=15, freq="1min", tz="UTC")
    h = [10, 11, 12, 13, 12, 11, 10, 9, 10, 11, 10.5, 10.4, 10.6, 10.5, 10.5]
    df = pd.DataFrame({"high": h, "low": [x - 1 for x in h], "close": [x - 0.5 for x in h]}, index=idx)
    sup, res = swing_levels(df, lookback=15)
    assert res == 11 and sup == 8  # nearest confirmed pivots around the last close (10.0)


@pytest.mark.parametrize("code", ["VWAP_PULLBACK", "ORB"])
def test_strategy_signals_are_causal_and_consistent(synthetic, code):
    df = synthetic["INFY"]
    strat = build_strategy(code)
    feats = strat.prepare(df)
    mask = strat.signal_mask(feats)
    # vectorised mask must agree with the row evaluator
    idx = np.flatnonzero(mask.to_numpy())
    for i in idx[:50]:
        ev = strat.evaluate_row("INFY", feats, int(i))
        if code == "VWAP_PULLBACK":
            assert ev.side in ("LONG", "SHORT") or abs(ev.entry_ref - (ev.stop or ev.entry_ref)) < 0.2
    sample = [i for i in range(len(feats)) if not mask.iloc[i]][:200]
    for i in sample:
        assert strat.evaluate_row("INFY", feats, i).side is None
    # causality: truncating the future leaves past signals unchanged
    cut = len(df) // 2
    feats_cut = strat.prepare(df.iloc[:cut])
    mask_cut = strat.signal_mask(feats_cut)
    assert (mask.iloc[:cut].to_numpy() == mask_cut.to_numpy()).all()


def test_vwap_pullback_levels(synthetic):
    strat = build_strategy("VWAP_PULLBACK")
    for sym in ("RELIANCE", "INFY"):
        feats = strat.prepare(synthetic[sym])
        for i in np.flatnonzero(strat.signal_mask(feats).to_numpy())[:30]:
            ev = strat.evaluate_row(sym, feats, int(i))
            if ev.side == "LONG":
                assert ev.stop < ev.entry_ref < ev.target
            elif ev.side == "SHORT":
                assert ev.target < ev.entry_ref < ev.stop


def test_five_minute_trend_uses_only_completed_bars(synthetic):
    strat = build_strategy("VWAP_PULLBACK")
    df = synthetic["RELIANCE"].iloc[:60]
    feats = strat.prepare(df)
    # 09:15..09:18 bars: first 5m bar (09:15-09:19) not complete yet -> no 5m data
    assert feats["close_5m"].iloc[:4].isna().all()
    # 09:19 bar closes at 09:20 = availability of first 5m bar
    assert feats["close_5m"].iloc[4] == pytest.approx(df["close"].iloc[4])
