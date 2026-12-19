"""Database tests. Run against SQLite by default; CI also runs them against MySQL 8 via TEST_DATABASE_URL."""
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app.core.clock import as_db, from_db
from app.database.models import (
    AgentDecision,
    AgentRun,
    Base,
    MarketCandle,
    NewsArticle,
    Order,
    PaperTradingSession,
    Stock,
    TradingSignal,
)
from app.database.session import make_engine
from sqlalchemy.orm import sessionmaker

URL = os.environ.get("TEST_DATABASE_URL", "sqlite:///:memory:")
EXPECTED = {"stocks", "market_candles", "market_quotes", "indicators", "strategies", "strategy_configs", "agent_runs",
            "agent_decisions", "news_articles", "news_sentiment", "trading_signals", "orders", "trades", "positions",
            "portfolios", "daily_pnl", "backtests", "backtest_trades", "risk_events", "execution_logs",
            "paper_trading_sessions", "validation_reports"}


@pytest.fixture
def sf():
    eng = make_engine(URL)
    if not URL.startswith("sqlite"):
        Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield sessionmaker(bind=eng, expire_on_commit=False)
    if not URL.startswith("sqlite"):
        Base.metadata.drop_all(eng)


def test_all_required_tables_exist(sf):
    names = set(inspect(sf.kw["bind"]).get_table_names())
    assert EXPECTED <= names


def test_candle_uniqueness(sf):
    with sf() as s:
        st = Stock(symbol="ABC", name="ABC")
        s.add(st)
        s.flush()
        ts = as_db(datetime(2026, 12, 18, 3, 45, tzinfo=UTC))
        s.add(MarketCandle(stock_id=st.id, timeframe="1m", ts=ts, open=1, high=1, low=1, close=1, volume=1, source="csv"))
        s.commit()
        s.add(MarketCandle(stock_id=st.id, timeframe="1m", ts=ts, open=2, high=2, low=2, close=2, volume=1, source="csv"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_signal_and_order_idempotency(sf):
    with sf() as s:
        st = Stock(symbol="XYZ", name="XYZ")
        sess = PaperTradingSession(status="RUNNING", data_source="mock", started_at=as_db(datetime.now(UTC)),
                                   trading_config_version=1, strategy_code="VWAP_PULLBACK", strategy_version=1)
        s.add_all([st, sess])
        s.flush()
        kw = dict(stock_id=st.id, strategy_code="VWAP_PULLBACK", strategy_version=1, side="LONG",
                  bar_ts=as_db(datetime.now(UTC)), status="CANDIDATE", data_source="mock")
        s.add(TradingSignal(signal_key="k1", **kw))
        s.commit()
        s.add(TradingSignal(signal_key="k1", **kw))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
        okw = dict(session_id=sess.id, stock_id=st.id, symbol="XYZ", side="BUY", order_type="MARKET", purpose="ENTRY",
                   quantity=1, status="OPEN", submitted_at=as_db(datetime.now(UTC)), eligible_at=as_db(datetime.now(UTC)))
        s.add(Order(client_order_id="E-1", **okw))
        s.commit()
        s.add(Order(client_order_id="E-1", **okw))
        with pytest.raises(IntegrityError):
            s.commit()


def test_agent_audit_trail_cascade_and_json(sf):
    with sf() as s:
        run = AgentRun(id="r1", signal_key="k", symbol="X", strategy_code="S", strategy_version=1,
                       bar_ts=as_db(datetime.now(UTC)), mode="paper", data_source="mock", status="COMPLETED",
                       started_at=as_db(datetime.now(UTC)), summary={"failed_checks": ["risk_approved"]})
        run.decisions.append(AgentDecision(agent_name="risk", status="OK", output={"approved": False, "reasons": ["X"]},
                                           started_at=as_db(datetime.now(UTC))))
        s.add(run)
        s.commit()
        d = s.scalar(select(AgentDecision).where(AgentDecision.run_id == "r1"))
        assert d.output["reasons"] == ["X"]
        s.delete(run)
        s.commit()
        assert s.scalar(select(AgentDecision).where(AgentDecision.run_id == "r1")) is None


def test_news_dedupe_by_hash_and_utc_roundtrip(sf):
    pub = datetime(2026, 12, 18, 4, 35, tzinfo=UTC)
    with sf() as s:
        s.add(NewsArticle(provider="nse_rss", content_hash="h", headline="x", published_at=as_db(pub),
                          ingested_at=as_db(pub + timedelta(minutes=2))))
        s.commit()
        a = s.scalar(select(NewsArticle))
        assert from_db(a.published_at) == pub
        s.add(NewsArticle(provider="other", content_hash="h", headline="x", published_at=as_db(pub),
                          ingested_at=as_db(pub)))
        with pytest.raises(IntegrityError):
            s.commit()
