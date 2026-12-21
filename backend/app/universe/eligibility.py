"""Liquidity and eligibility validation for trading-universe symbols.

A symbol is ELIGIBLE only when it is a known NSE equity (in `stocks`), mapped to a Dhan security id
when Dhan is the data source, and its recent REAL 1-minute data passes every filter. Symbols without
real data are UNVERIFIED: allowed only in mock/synthetic sessions (and labelled), excluded in Dhan
sessions. Spread is checked per trade by the volatility agent on live quotes.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import select

from app.database.models import MarketCandle, Stock
from app.indicators.core import atr

REAL_SOURCES = ("dhan", "csv", "csv_replay")


def evaluate_frame(df: pd.DataFrame, filters: dict) -> tuple[str, dict, list[str]]:
    """Metrics + PASS/FAIL for one symbol from 1-minute candles."""
    if df is None or len(df) < 30:
        return "UNVERIFIED", {}, ["insufficient data (<30 one-minute bars)"]
    days = df.index.tz_convert("Asia/Kolkata").date
    g = df.assign(tv=df["close"] * df["volume"]).groupby(days)
    daily_tv, daily_vol = g["tv"].sum(), g["volume"].sum()
    a = atr(df, 14)
    atr_pct = float((a / df["close"] * 100).dropna().tail(375).median()) if a.notna().any() else float("nan")
    m = {"days": int(len(daily_tv)), "avg_daily_traded_value": round(float(daily_tv.mean()), 0),
         "avg_daily_volume": round(float(daily_vol.mean()), 0), "last_price": round(float(df["close"].iloc[-1]), 2),
         "median_atr_pct_1m": None if np.isnan(atr_pct) else round(atr_pct, 4)}
    reasons = []
    if m["avg_daily_traded_value"] < filters["min_avg_daily_traded_value"]:
        reasons.append(f"traded value {m['avg_daily_traded_value']:.0f} < {filters['min_avg_daily_traded_value']:.0f}")
    if m["avg_daily_volume"] < filters["min_avg_daily_volume"]:
        reasons.append(f"volume {m['avg_daily_volume']:.0f} < {filters['min_avg_daily_volume']}")
    if not (filters["min_price"] <= m["last_price"] <= filters["max_price"]):
        reasons.append(f"price {m['last_price']} outside [{filters['min_price']}, {filters['max_price']}]")
    if m["median_atr_pct_1m"] is None or not (filters["min_atr_pct"] <= m["median_atr_pct_1m"] <= filters["max_atr_pct"]):
        reasons.append(f"ATR% {m['median_atr_pct_1m']} outside [{filters['min_atr_pct']}, {filters['max_atr_pct']}]")
    return ("FAIL" if reasons else "PASS"), m, reasons


def validate_symbols(s, symbols: list[str], filters: dict, *, require_dhan_id: bool = False,
                     frames: dict[str, pd.DataFrame] | None = None, data_basis: str | None = None,
                     lookback_days: int = 15) -> dict:
    stocks = {x.symbol: x for x in s.scalars(select(Stock).where(Stock.symbol.in_(symbols))).all()}
    since = (datetime.now(UTC) - timedelta(days=lookback_days)).replace(tzinfo=None)
    results = {}
    for sym in symbols:
        st = stocks.get(sym)
        reasons = []
        if st is None:
            results[sym] = {"status": "FAIL", "reasons": ["unknown symbol (not in stocks master)"], "metrics": {}}
            continue
        if st.is_index:
            results[sym] = {"status": "FAIL", "reasons": ["index, not tradable"], "metrics": {}}
            continue
        if require_dhan_id and not st.dhan_security_id:
            reasons.append("no Dhan security id (run instrument sync)")
        if frames is not None:
            df = frames.get(sym)
            basis = data_basis or "session warm-up data"
        else:
            rows = s.execute(select(MarketCandle.ts, MarketCandle.open, MarketCandle.high, MarketCandle.low,
                                    MarketCandle.close, MarketCandle.volume)
                             .where(MarketCandle.stock_id == st.id, MarketCandle.timeframe == "1m",
                                    MarketCandle.ts >= since, MarketCandle.source.in_(REAL_SOURCES))
                             .order_by(MarketCandle.ts)).all()
            df = None
            if rows:
                df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
                df.index = pd.DatetimeIndex(pd.to_datetime(df.pop("ts"))).tz_localize("UTC")
                df = df.astype(float)
            basis = "stored real candles (last %d days)" % lookback_days
        status, metrics, r2 = evaluate_frame(df, filters)
        reasons += r2
        if reasons and status == "PASS":
            status = "FAIL"
        results[sym] = {"status": status, "reasons": reasons, "metrics": metrics, "data_basis": basis}
    counts = {k: sum(1 for v in results.values() if v["status"] == k) for k in ("PASS", "FAIL", "UNVERIFIED")}
    return {"checked_at": datetime.now(UTC).isoformat(), "counts": counts, "filters": filters, "results": results}
