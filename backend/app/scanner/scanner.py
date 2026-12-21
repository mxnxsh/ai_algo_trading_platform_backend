"""Live market scanner: one snapshot row per watchlist symbol from the latest prepared features."""
from __future__ import annotations

from datetime import datetime

import pandas as pd

from app.core.clock import to_ist
from app.market_data.base import Quote
from app.strategies.base import Strategy


def _f(x, nd=2):
    return None if x is None or pd.isna(x) else round(float(x), nd)


def snapshot_row(symbol: str, feats: pd.DataFrame | None, strategy: Strategy, quote: Quote | None, now: datetime,
                 source: str, max_age_s: int = 90, tick: float = 0.05, allow_short: bool = True) -> dict:
    row = {"symbol": symbol, "source": source, "is_real_data": source in ("dhan", "csv", "csv_replay")}
    if feats is None or feats.empty:
        row.update(status="NO_DATA")
        return row
    i = len(feats) - 1
    r = feats.iloc[i]
    bar_close = feats.index[i] + pd.Timedelta(minutes=1)
    age = (pd.Timestamp(now) - bar_close).total_seconds()
    ev = strategy.evaluate_row(symbol, feats, i, tick, allow_short)
    day = feats.index[i].tz_convert("Asia/Kolkata").date()
    day_rows = feats[feats.index.tz_convert("Asia/Kolkata").date == day]
    row.update(
        status="STALE" if age > max_age_s else "LIVE",
        bar_time_ist=to_ist(bar_close.to_pydatetime()).strftime("%Y-%m-%d %H:%M"),
        bar_age_seconds=round(age, 1),
        ltp=quote.ltp if quote else _f(r["close"]),
        day_change_pct=_f((float(r["close"]) / float(day_rows["open"].iloc[0]) - 1) * 100, 3) if len(day_rows) else None,
        volume=int(day_rows["volume"].sum()) if len(day_rows) else 0,
        vwap=_f(r["vwap"]), ema_fast=_f(r["ema_fast"]), ema_slow=_f(r["ema_slow"]), rsi=_f(r["rsi"]), atr=_f(r["atr"], 3),
        atr_pct=_f(r["atr_pct"], 3), rel_volume=_f(r["rel_volume"]),
        spread_pct=_f(quote.spread_pct, 4) if quote and quote.spread_pct is not None else None,
        bid=quote.bid if quote else None, ask=quote.ask if quote else None,
        trend_5m=str(r.get("trend_5m", "NONE")),
        trend=("BULLISH" if r["ema_fast"] > r["ema_slow"] and r["close"] > r["vwap"] else
               "BEARISH" if r["ema_fast"] < r["ema_slow"] and r["close"] < r["vwap"] else "SIDEWAYS")
        if not pd.isna(r["ema_slow"]) and not pd.isna(r["vwap"]) else "UNKNOWN",
        signal=ev.side or "NONE",
        failed_conditions=ev.failed[:6],
    )
    return row
