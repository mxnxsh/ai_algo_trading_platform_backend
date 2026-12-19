"""Application service container (built once in the FastAPI lifespan)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select

from app.core.clock import MarketCalendar, get_calendar
from app.core.config import Settings
from app.database.models import Stock
from app.database.session import session_factory
from app.news.providers import MarketauxProvider, MockNewsProvider, NewsProvider, NseRssProvider
from app.news.sentiment import SentimentAnalyzer
from app.news.service import NewsService
from app.paper_trading.engine import TradingEngine
from app.services.event_bus import EventBus
from app.services.redis_client import KeyValueStore
from app.validation.program import ValidationService

log = logging.getLogger(__name__)


@dataclass
class Container:
    settings: Settings
    kv: KeyValueStore
    bus: EventBus
    calendar: MarketCalendar
    news: NewsService
    engine: TradingEngine
    validation: ValidationService
    interrupted_sessions: list[int] = field(default_factory=list)
    backtest_tasks: dict = field(default_factory=dict)


def build_news_providers(settings: Settings, sf) -> tuple[list[NewsProvider], list[str]]:
    providers: list[NewsProvider] = []
    notes = []
    for name in settings.news_providers:
        if name == "nse_rss":
            providers.append(NseRssProvider())
        elif name == "marketaux":
            if settings.marketaux_api_token:
                providers.append(MarketauxProvider(settings.marketaux_api_token.get_secret_value()))
            else:
                notes.append("marketaux configured but MARKETAUX_API_TOKEN missing")
        elif name == "mock":
            with sf() as s:
                names = {x.symbol: x.name for x in s.scalars(select(Stock).where(Stock.is_index.is_(False))).all()}
            providers.append(MockNewsProvider(names))
        else:
            notes.append(f"unknown news provider {name}")
    return providers, notes


def build_container(settings: Settings) -> Container:
    from app.llm.provider import build_llm

    sf = session_factory()
    kv = KeyValueStore(settings.redis_url)
    bus = EventBus(kv if kv.backend == "redis" else None)
    cal = get_calendar(settings.data_dir)
    providers, notes = build_news_providers(settings, sf)
    for n in notes:
        log.warning(n)
    news = NewsService(sf, providers, SentimentAnalyzer(settings.finbert_enabled), build_llm(settings), bus,
                       settings.news_poll_seconds)
    news.load_mapper()
    validation = ValidationService(sf, cal)

    async def on_day_closed(session_id, day):
        with sf() as s:
            from app.database.models import PaperTradingSession

            sess = s.get(PaperTradingSession, session_id)
            eligible = bool(sess and sess.is_validation_eligible and sess.validation_program_id)
            pid = sess.validation_program_id if sess else None
        if eligible:
            validation.daily_report(day, program_id=pid)

    engine = TradingEngine(settings, sf, bus, kv, news, cal, on_day_closed=on_day_closed)
    return Container(settings, kv, bus, cal, news, engine, validation)
