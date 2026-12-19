"""Candle data quality checks: OHLC sanity, duplicates, gaps, session bounds, staleness."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pandas as pd

from app.core.clock import IST, MarketCalendar


@dataclass
class DataQualityReport:
    rows_in: int = 0
    rows_out: int = 0
    duplicates_removed: int = 0
    invalid_ohlc_removed: int = 0
    outside_session_removed: int = 0
    missing_bars: int = 0
    days: int = 0
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def clean_candles(df: pd.DataFrame, calendar: MarketCalendar | None = None,
                  freq: str = "1min") -> tuple[pd.DataFrame, DataQualityReport]:
    """Return a cleaned copy. Never forward-fills: missing bars are counted, not invented."""
    rep = DataQualityReport(rows_in=len(df))
    if df.empty:
        return df, rep
    if df.index.tz is None:
        raise ValueError("candle index must be tz-aware")
    out = df.sort_index()
    dup = out.index.duplicated(keep="last")
    rep.duplicates_removed = int(dup.sum())
    out = out[~dup]

    bad = (
        (out["high"] < out[["open", "close"]].max(axis=1))
        | (out["low"] > out[["open", "close"]].min(axis=1))
        | (out["low"] <= 0)
        | (out["volume"] < 0)
        | out[["open", "high", "low", "close"]].isna().any(axis=1)
    )
    rep.invalid_ohlc_removed = int(bad.sum())
    out = out[~bad]

    ist_idx = out.index.tz_convert(IST)
    mins = ist_idx.hour * 60 + ist_idx.minute
    in_session = pd.Series((mins >= 9 * 60 + 15) & (mins < 15 * 60 + 30), index=out.index)
    if calendar is not None:
        trading = pd.Series([_safe_trading(calendar, d) for d in ist_idx.date], index=out.index)
        in_session &= trading
    rep.outside_session_removed = int((~in_session).sum())
    out = out[in_session]

    if not out.empty:
        ist_idx = out.index.tz_convert(IST)
        days = pd.Series(ist_idx.date, index=out.index)
        rep.days = int(days.nunique())
        step = pd.Timedelta(freq)
        for _, grp in out.groupby(days.values):
            expected = int((grp.index[-1] - grp.index[0]) / step) + 1
            rep.missing_bars += max(0, expected - len(grp))
    if rep.missing_bars:
        rep.issues.append(f"{rep.missing_bars} missing bars (not filled)")
    if rep.duplicates_removed:
        rep.issues.append(f"{rep.duplicates_removed} duplicate bars removed")
    if rep.invalid_ohlc_removed:
        rep.issues.append(f"{rep.invalid_ohlc_removed} invalid OHLC rows removed")
    rep.rows_out = len(out)
    return out, rep


def _safe_trading(cal: MarketCalendar, d) -> bool:
    try:
        return cal.is_trading_day(d)
    except Exception:
        return d.weekday() < 5


def is_stale(last_ts: datetime | None, now: datetime, max_age_seconds: int) -> bool:
    if last_ts is None:
        return True
    return (now - last_ts) > timedelta(seconds=max_age_seconds)


def validate_tick_timestamp(tick_ts: datetime, received_at: datetime, max_future_s: int = 5,
                            max_age_s: int = 120) -> str | None:
    """Return a reason string if the tick timestamp is implausible."""
    if tick_ts.tzinfo is None:
        return "naive_timestamp"
    if tick_ts - received_at > timedelta(seconds=max_future_s):
        return "timestamp_in_future"
    if received_at - tick_ts > timedelta(seconds=max_age_s):
        return "timestamp_too_old"
    return None
