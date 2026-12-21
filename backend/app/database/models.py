"""SQLAlchemy 2 ORM models. All datetimes are naive UTC (see app.core.clock.as_db)."""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def Money():  # noqa: N802
    return Numeric(18, 4, asdecimal=False)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


# ---------------------------------------------------------------- reference data
class Stock(TimestampMixin, Base):
    __tablename__ = "stocks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), default="NSE", nullable=False)
    isin: Mapped[str | None] = mapped_column(String(16))
    sector: Mapped[str | None] = mapped_column(String(64), index=True)
    dhan_security_id: Mapped[str | None] = mapped_column(String(16))
    dhan_segment: Mapped[str] = mapped_column(String(16), default="NSE_EQ", nullable=False)
    tick_size: Mapped[float] = mapped_column(Float, default=0.05, nullable=False)
    intraday_short_allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_index: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    aliases: Mapped[list | None] = mapped_column(JSON)


# ---------------------------------------------------------------- market data
class MarketCandle(Base):
    __tablename__ = "market_candles"
    __table_args__ = (
        UniqueConstraint("stock_id", "timeframe", "ts", name="uq_candle"),
        Index("ix_candle_ts", "ts"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id", ondelete="CASCADE"), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(4), nullable=False)  # 1m, 5m
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # bar start, UTC
    open: Mapped[float] = mapped_column(Money(), nullable=False)
    high: Mapped[float] = mapped_column(Money(), nullable=False)
    low: Mapped[float] = mapped_column(Money(), nullable=False)
    close: Mapped[float] = mapped_column(Money(), nullable=False)
    volume: Mapped[int] = mapped_column(Numeric(20, 0, asdecimal=False), default=0, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # mock, csv, dhan, synthetic
    is_filled_gap: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class MarketQuote(Base):
    __tablename__ = "market_quotes"
    __table_args__ = (Index("ix_quote_stock_ts", "stock_id", "ts"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id", ondelete="CASCADE"), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ltp: Mapped[float] = mapped_column(Money(), nullable=False)
    bid: Mapped[float | None] = mapped_column(Money())
    ask: Mapped[float | None] = mapped_column(Money())
    bid_qty: Mapped[int | None] = mapped_column(Integer)
    ask_qty: Mapped[int | None] = mapped_column(Integer)
    volume: Mapped[int | None] = mapped_column(Numeric(20, 0, asdecimal=False))
    source: Mapped[str] = mapped_column(String(16), nullable=False)


class IndicatorValue(Base):
    __tablename__ = "indicators"
    __table_args__ = (UniqueConstraint("stock_id", "timeframe", "ts", name="uq_indicator"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id", ondelete="CASCADE"), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(4), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ema9: Mapped[float | None] = mapped_column(Float)
    ema21: Mapped[float | None] = mapped_column(Float)
    vwap: Mapped[float | None] = mapped_column(Float)
    rsi14: Mapped[float | None] = mapped_column(Float)
    atr14: Mapped[float | None] = mapped_column(Float)
    vol_sma20: Mapped[float | None] = mapped_column(Float)
    rel_volume: Mapped[float | None] = mapped_column(Float)
    extra: Mapped[dict | None] = mapped_column(JSON)


# ---------------------------------------------------------------- strategy & config
class Strategy(TimestampMixin, Base):
    __tablename__ = "strategies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_type: Mapped[str] = mapped_column(String(32), nullable=False, default="VWAP_PULLBACK")
    description: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    experimental: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)  # active strategy_configs version
    validation_rules: Mapped[dict | None] = mapped_column(JSON)
    configs: Mapped[list["StrategyConfig"]] = relationship(back_populates="strategy", cascade="all, delete-orphan")


class StrategyConfig(Base):
    __tablename__ = "strategy_configs"
    __table_args__ = (UniqueConstraint("strategy_id", "version", name="uq_strategy_version"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    change_note: Mapped[str | None] = mapped_column(String(512))
    created_by: Mapped[str] = mapped_column(String(64), default="system", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    strategy: Mapped[Strategy] = relationship(back_populates="configs")


class TradingConfigVersion(Base):
    """Resolved runtime configuration snapshot. Sessions, signals, positions, trades and agent runs
    reference `version`, so every trade keeps the exact configuration it was generated with."""

    __tablename__ = "trading_configs"
    __table_args__ = (UniqueConstraint("config_hash", name="uq_trading_config_hash"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    config_hash: Mapped[str | None] = mapped_column(String(64))
    sources: Mapped[dict | None] = mapped_column(JSON)  # {"risk/default": 3, "strategy/VWAP_PULLBACK": 2, ...}
    config: Mapped[dict] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    change_note: Mapped[str | None] = mapped_column(String(512))
    created_by: Mapped[str] = mapped_column(String(64), default="system", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


# ---------------------------------------------------------------- sessions & validation
class ValidationProgram(TimestampMixin, Base):
    __tablename__ = "validation_programs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ACTIVE, COMPLETED, ABORTED
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    start_trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    trading_config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    readiness: Mapped[dict] = mapped_column(JSON, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)


class PaperTradingSession(TimestampMixin, Base):
    __tablename__ = "paper_trading_sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # RUNNING, PAUSED, STOPPED, HALTED
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)  # mock, csv_replay, dhan
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_heartbeat: Mapped[datetime | None] = mapped_column(DateTime)
    trading_config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    validation_program_id: Mapped[int | None] = mapped_column(ForeignKey("validation_programs.id"))
    is_validation_eligible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pause_reason: Mapped[str | None] = mapped_column(String(256))
    notes: Mapped[str | None] = mapped_column(Text)


class ValidationReport(Base):
    __tablename__ = "validation_reports"
    __table_args__ = (UniqueConstraint("program_id", "report_type", "trade_date", name="uq_validation_report"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("validation_programs.id", ondelete="CASCADE"), nullable=False)
    report_type: Mapped[str] = mapped_column(String(16), nullable=False)  # daily, milestone, final
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    calendar_day: Mapped[int] = mapped_column(Integer, nullable=False)
    trading_session_day: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


# ---------------------------------------------------------------- agents
class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint("signal_key", "attempt", name="uq_agent_run_attempt"),
        Index("ix_agent_run_started", "started_at"),
        Index("ix_agent_run_symbol", "symbol"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    signal_key: Mapped[str] = mapped_column(String(160), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    bar_ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)  # paper, backtest
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # RUNNING, COMPLETED, FAILED, ABANDONED
    config_snapshot_version: Mapped[int | None] = mapped_column(Integer)
    decision: Mapped[str | None] = mapped_column(String(8))
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[float | None] = mapped_column(Float)
    summary: Mapped[dict | None] = mapped_column(JSON)
    decisions: Mapped[list["AgentDecision"]] = relationship(back_populates="run", cascade="all, delete-orphan")


class AgentDecision(Base):
    __tablename__ = "agent_decisions"
    __table_args__ = (Index("ix_agent_decision_agent", "agent_name", "started_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_name: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # OK, FAILED, TIMEOUT, SKIPPED
    recommendation: Mapped[str | None] = mapped_column(String(32))
    confidence: Mapped[float | None] = mapped_column(Float)
    output: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    duration_ms: Mapped[float | None] = mapped_column(Float)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    run: Mapped[AgentRun] = relationship(back_populates="decisions")


# ---------------------------------------------------------------- news
class NewsArticle(Base):
    __tablename__ = "news_articles"
    __table_args__ = (Index("ix_news_published", "published_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(256))
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    url: Mapped[str | None] = mapped_column(String(1024))
    headline: Mapped[str] = mapped_column(String(1024), nullable=False)
    body: Mapped[str | None] = mapped_column(Text)
    source_name: Mapped[str | None] = mapped_column(String(128))
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    is_mock: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    symbols: Mapped[list | None] = mapped_column(JSON)
    event_category: Mapped[str | None] = mapped_column(String(32))
    raw: Mapped[dict | None] = mapped_column(JSON)
    sentiments: Mapped[list["NewsSentiment"]] = relationship(back_populates="article", cascade="all, delete-orphan")


class NewsSentiment(Base):
    __tablename__ = "news_sentiment"
    __table_args__ = (UniqueConstraint("article_id", "stock_id", name="uq_news_sentiment"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("news_articles.id", ondelete="CASCADE"), nullable=False)
    stock_id: Mapped[int | None] = mapped_column(ForeignKey("stocks.id", ondelete="SET NULL"))
    sentiment: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    impact_score: Mapped[float] = mapped_column(Float, nullable=False)
    event_category: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    summary_model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    article: Mapped[NewsArticle] = relationship(back_populates="sentiments")


# ---------------------------------------------------------------- trading
class TradingSignal(Base):
    __tablename__ = "trading_signals"
    __table_args__ = (Index("ix_signal_created", "created_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id"), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    bar_ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    entry_price: Mapped[float | None] = mapped_column(Money())
    stop_loss: Mapped[float | None] = mapped_column(Money())
    target_price: Mapped[float | None] = mapped_column(Money())
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_run_id: Mapped[str | None] = mapped_column(String(36))
    rejection_reasons: Mapped[list | None] = mapped_column(JSON)
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    config_snapshot_version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (Index("ix_order_status", "status"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("trading_signals.id"))
    position_id: Mapped[int | None] = mapped_column(ForeignKey("positions.id"))
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(4), nullable=False)  # BUY, SELL
    order_type: Mapped[str] = mapped_column(String(8), nullable=False)  # MARKET, LIMIT, SL_M
    purpose: Mapped[str] = mapped_column(String(8), nullable=False)  # ENTRY, STOP, TARGET, EXIT
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    limit_price: Mapped[float | None] = mapped_column(Money())
    trigger_price: Mapped[float | None] = mapped_column(Money())
    avg_fill_price: Mapped[float | None] = mapped_column(Money())
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(String(256))
    submitted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    eligible_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # submitted + latency
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    is_paper: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    meta: Mapped[dict | None] = mapped_column(JSON)
    fills: Mapped[list["Fill"]] = relationship(back_populates="order", cascade="all, delete-orphan")


class Fill(Base):
    __tablename__ = "fills"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[float] = mapped_column(Money(), nullable=False)
    charges: Mapped[float] = mapped_column(Money(), nullable=False)
    charges_detail: Mapped[dict | None] = mapped_column(JSON)
    order: Mapped[Order] = relationship(back_populates="fills")


class Position(TimestampMixin, Base):
    __tablename__ = "positions"
    __table_args__ = (Index("ix_position_status", "session_id", "status"),
                      UniqueConstraint("session_id", "ref", name="uq_position_ref"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ref: Mapped[str] = mapped_column(String(32), nullable=False)  # broker position id, stable across restarts
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("trading_signals.id"))
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # LONG, SHORT
    status: Mapped[str] = mapped_column(String(8), nullable=False)  # OPEN, CLOSED
    meta: Mapped[dict | None] = mapped_column(JSON)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    open_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    avg_entry_price: Mapped[float] = mapped_column(Money(), nullable=False)
    avg_exit_price: Mapped[float | None] = mapped_column(Money())
    initial_stop: Mapped[float] = mapped_column(Money(), nullable=False)
    stop_loss: Mapped[float] = mapped_column(Money(), nullable=False)
    target_price: Mapped[float] = mapped_column(Money(), nullable=False)
    last_price: Mapped[float | None] = mapped_column(Money())
    opened_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    realized_pnl: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    charges: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    exit_reason: Mapped[str | None] = mapped_column(String(32))
    max_favorable: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    max_adverse: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    config_snapshot_version: Mapped[int | None] = mapped_column(Integer)


class Trade(Base):
    """A completed round trip (position closed)."""

    __tablename__ = "trades"
    __table_args__ = (Index("ix_trade_exit", "exit_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    position_id: Mapped[int] = mapped_column(ForeignKey("positions.id"), unique=True, nullable=False)
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("trading_signals.id"))
    decision_run_id: Mapped[str | None] = mapped_column(String(36))
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_price: Mapped[float] = mapped_column(Money(), nullable=False)
    exit_price: Mapped[float] = mapped_column(Money(), nullable=False)
    entry_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    exit_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    gross_pnl: Mapped[float] = mapped_column(Money(), nullable=False)
    charges: Mapped[float] = mapped_column(Money(), nullable=False)
    net_pnl: Mapped[float] = mapped_column(Money(), nullable=False)
    r_multiple: Mapped[float | None] = mapped_column(Float)
    planned_rr: Mapped[float | None] = mapped_column(Float)
    exit_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    holding_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    market_regime: Mapped[str | None] = mapped_column(String(24))
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    config_snapshot_version: Mapped[int | None] = mapped_column(Integer, index=True)
    explanation: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class Portfolio(Base):
    __tablename__ = "portfolios"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("paper_trading_sessions.id"), unique=True, nullable=False)
    initial_capital: Mapped[float] = mapped_column(Money(), nullable=False)
    cash: Mapped[float] = mapped_column(Money(), nullable=False)
    blocked: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    realized_pnl: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    charges_paid: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    peak_equity: Mapped[float] = mapped_column(Money(), nullable=False)
    max_drawdown_pct: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class DailyPnl(Base):
    __tablename__ = "daily_pnl"
    __table_args__ = (UniqueConstraint("session_id", "trade_date", name="uq_daily_pnl"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("paper_trading_sessions.id"), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    wins: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    losses: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    gross_pnl: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    charges: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    net_pnl: Mapped[float] = mapped_column(Money(), default=0.0, nullable=False)
    equity_close: Mapped[float] = mapped_column(Money(), nullable=False)
    max_intraday_drawdown_pct: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)


# ---------------------------------------------------------------- backtests
class Backtest(Base):
    __tablename__ = "backtests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    group_id: Mapped[str | None] = mapped_column(String(36), index=True)  # comparative / walk-forward group
    variant: Mapped[str] = mapped_column(String(8), nullable=False)  # A, B, C, D
    split: Mapped[str] = mapped_column(String(24), default="all", nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False)
    symbols: Mapped[list] = mapped_column(JSON, nullable=False)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    config_snapshot: Mapped[dict | None] = mapped_column(JSON)
    metrics: Mapped[dict | None] = mapped_column(JSON)
    equity_curve: Mapped[list | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    trades: Mapped[list["BacktestTrade"]] = relationship(back_populates="backtest", cascade="all, delete-orphan")


class BacktestTrade(Base):
    __tablename__ = "backtest_trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    backtest_id: Mapped[int] = mapped_column(ForeignKey("backtests.id", ondelete="CASCADE"), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    exit_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    entry_price: Mapped[float] = mapped_column(Money(), nullable=False)
    exit_price: Mapped[float] = mapped_column(Money(), nullable=False)
    gross_pnl: Mapped[float] = mapped_column(Money(), nullable=False)
    charges: Mapped[float] = mapped_column(Money(), nullable=False)
    net_pnl: Mapped[float] = mapped_column(Money(), nullable=False)
    exit_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    market_regime: Mapped[str | None] = mapped_column(String(24))
    features: Mapped[dict | None] = mapped_column(JSON)
    backtest: Mapped[Backtest] = relationship(back_populates="trades")


# ---------------------------------------------------------------- audit
class RiskEvent(Base):
    __tablename__ = "risk_events"
    __table_args__ = (Index("ix_risk_event_ts", "ts"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)  # INFO, WARN, CRITICAL
    symbol: Mapped[str | None] = mapped_column(String(32))
    signal_key: Mapped[str | None] = mapped_column(String(160))
    detail: Mapped[dict | None] = mapped_column(JSON)


class ExecutionLog(Base):
    __tablename__ = "execution_logs"
    __table_args__ = (Index("ix_exec_log_ts", "ts"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("paper_trading_sessions.id"))
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    level: Mapped[str] = mapped_column(String(8), default="INFO", nullable=False)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    symbol: Mapped[str | None] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(String(1024), nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSON)


# ================================================================ configuration management
class ConfigEntityMixin:
    """Common columns for every configuration entity: unique id + name, current value, validation
    rules (JSON schema + hard limits), version, enabled flag and timestamps."""

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(512))
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    validation_rules: Mapped[dict | None] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class StatusMixin:
    """Connection/test status for providers and models."""

    last_test_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_latency_ms: Mapped[float | None] = mapped_column(Float)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(1024))


class SystemConfig(ConfigEntityMixin, Base):
    __tablename__ = "system_configs"
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)


class TradingModeConfig(ConfigEntityMixin, Base):
    __tablename__ = "trading_mode_configs"


class RiskConfig(ConfigEntityMixin, Base):
    __tablename__ = "risk_configs"


class AIProvider(ConfigEntityMixin, StatusMixin, Base):
    __tablename__ = "ai_providers"
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)


class AIModel(ConfigEntityMixin, StatusMixin, Base):
    __tablename__ = "ai_models"
    provider_id: Mapped[int] = mapped_column(ForeignKey("ai_providers.id"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # chat | sentiment
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class AIUsageLog(Base):
    __tablename__ = "ai_usage_logs"
    __table_args__ = (Index("ix_ai_usage_ts", "ts"), Index("ix_ai_usage_model", "model_id", "ts"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    model_id: Mapped[int | None] = mapped_column(ForeignKey("ai_models.id", ondelete="SET NULL"))
    model_name: Mapped[str] = mapped_column(String(64), nullable=False)
    agent: Mapped[str | None] = mapped_column(String(32))
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    latency_ms: Mapped[float | None] = mapped_column(Float)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    attempt: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    fallback_from: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(1024))


class AgentConfig(ConfigEntityMixin, Base):
    __tablename__ = "agent_configs"


class MarketDataProviderConfig(ConfigEntityMixin, StatusMixin, Base):
    __tablename__ = "market_data_providers"
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)


class NewsProviderConfig(ConfigEntityMixin, StatusMixin, Base):
    __tablename__ = "news_providers"
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)


class TradingUniverse(ConfigEntityMixin, Base):
    __tablename__ = "trading_universe"
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # index | custom
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    eligibility: Mapped[dict | None] = mapped_column(JSON)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime)


class ConfigurationVersion(Base):
    __tablename__ = "configuration_versions"
    __table_args__ = (UniqueConstraint("domain", "name", "version", name="uq_config_version"),
                      Index("ix_config_version_domain", "domain", "name"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    change_note: Mapped[str | None] = mapped_column(String(512))
    impact: Mapped[list | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class ConfigurationAuditLog(Base):
    __tablename__ = "configuration_audit_logs"
    __table_args__ = (Index("ix_config_audit_ts", "ts"), Index("ix_config_audit_domain", "domain", "name"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    client_ip: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    domain: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str | None] = mapped_column(String(64))
    from_version: Mapped[int | None] = mapped_column(Integer)
    to_version: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    note: Mapped[str | None] = mapped_column(String(512))
    detail: Mapped[dict | None] = mapped_column(JSON)
