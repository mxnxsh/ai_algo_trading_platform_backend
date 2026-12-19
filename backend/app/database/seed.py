"""Idempotent seed: reference stocks, strategies, default configs.

Dhan security IDs are intentionally NOT hardcoded. Run scripts/sync_dhan_instruments.py to fill
them from Dhan's official instrument master.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.trading_config import TradingConfig
from app.database.models import Stock, Strategy, StrategyConfig, TradingConfigVersion

SEED_STOCKS: list[dict] = [
    {"symbol": "NIFTY50", "name": "Nifty 50 Index", "sector": "INDEX", "is_index": True,
     "dhan_segment": "IDX_I", "intraday_short_allowed": False, "aliases": ["nifty", "nifty 50"]},
    {"symbol": "RELIANCE", "name": "Reliance Industries Ltd", "sector": "Energy", "aliases": ["reliance industries", "ril"]},
    {"symbol": "HDFCBANK", "name": "HDFC Bank Ltd", "sector": "Financials", "aliases": ["hdfc bank"]},
    {"symbol": "ICICIBANK", "name": "ICICI Bank Ltd", "sector": "Financials", "aliases": ["icici bank"]},
    {"symbol": "INFY", "name": "Infosys Ltd", "sector": "IT", "aliases": ["infosys"]},
    {"symbol": "TCS", "name": "Tata Consultancy Services Ltd", "sector": "IT", "aliases": ["tata consultancy", "tcs"]},
    {"symbol": "SBIN", "name": "State Bank of India", "sector": "Financials", "aliases": ["state bank of india", "sbi"]},
    {"symbol": "AXISBANK", "name": "Axis Bank Ltd", "sector": "Financials", "aliases": ["axis bank"]},
    {"symbol": "KOTAKBANK", "name": "Kotak Mahindra Bank Ltd", "sector": "Financials", "aliases": ["kotak mahindra bank", "kotak bank"]},
    {"symbol": "LT", "name": "Larsen & Toubro Ltd", "sector": "Industrials", "aliases": ["larsen & toubro", "larsen and toubro", "l&t"]},
    {"symbol": "ITC", "name": "ITC Ltd", "sector": "FMCG", "aliases": ["itc limited", "itc ltd"]},
    {"symbol": "BHARTIARTL", "name": "Bharti Airtel Ltd", "sector": "Telecom", "aliases": ["bharti airtel", "airtel"]},
    {"symbol": "HINDUNILVR", "name": "Hindustan Unilever Ltd", "sector": "FMCG", "aliases": ["hindustan unilever", "hul"]},
    {"symbol": "BAJFINANCE", "name": "Bajaj Finance Ltd", "sector": "Financials", "aliases": ["bajaj finance"]},
    {"symbol": "MARUTI", "name": "Maruti Suzuki India Ltd", "sector": "Auto", "aliases": ["maruti suzuki", "maruti"]},
    {"symbol": "TATASTEEL", "name": "Tata Steel Ltd", "sector": "Metals", "aliases": ["tata steel"]},
]

STRATEGIES = [
    {"code": "VWAP_PULLBACK", "name": "VWAP Pullback Scalping", "enabled": True, "experimental": False,
     "description": "Trend-aligned pullback to EMA9/EMA21 above (below) VWAP with 5m confirmation."},
    {"code": "ORB", "name": "Opening Range Breakout (experimental)", "enabled": False, "experimental": True,
     "description": "Breakout of the first N-minute range with volume. Disabled until tested independently."},
]


def seed(session: Session) -> None:
    from app.strategies.registry import default_params

    for s in SEED_STOCKS:
        if session.scalar(select(Stock).where(Stock.symbol == s["symbol"])) is None:
            session.add(Stock(**s))
    for st in STRATEGIES:
        obj = session.scalar(select(Strategy).where(Strategy.code == st["code"]))
        if obj is None:
            obj = Strategy(**st)
            session.add(obj)
            session.flush()
            session.add(StrategyConfig(strategy_id=obj.id, version=1, params=default_params(st["code"]),
                                       is_active=True, change_note="initial defaults"))
    if session.scalar(select(TradingConfigVersion).limit(1)) is None:
        session.add(TradingConfigVersion(version=1, config=TradingConfig().model_dump(mode="json"),
                                         is_active=True, change_note="initial defaults from brief"))
    session.flush()
