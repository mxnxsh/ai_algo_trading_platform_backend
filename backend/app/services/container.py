"""Application service container (built once in the FastAPI lifespan).

All runtime settings are read from MySQL via ConfigService. Config-change listeners hot-apply the
domains that are safe to change at any time (logging, calendar, news providers, AI models,
notifications, websocket). Session-protected domains (risk, agents, strategy, universe, paper mode,
session, freshness, market data) reach a running engine only through a safe transition.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select

from app.configuration.schemas import NEWS_TYPES
from app.configuration.service import ConfigService
from app.core.clock import MarketCalendar, get_calendar
from app.core.config import Settings
from app.database.models import NewsProviderConfig, Stock
from app.database.session import session_factory
from app.llm.router import LLMRouter
from app.news.providers import MarketauxProvider, MockNewsProvider, NewsProvider, NseRssProvider
from app.news.sentiment import SentimentAnalyzer
from app.news.service import NewsService
from app.paper_trading.engine import TradingEngine
from app.services.event_bus import EventBus
from app.services.notifier import Notifier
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
    config: ConfigService
    llm: LLMRouter
    notifier: Notifier
    interrupted_sessions: list[int] = field(default_factory=list)
    backtest_tasks: dict = field(default_factory=dict)
    ws_settings: dict = field(default_factory=lambda: {"heartbeat_seconds": 25, "client_queue_size": 1000})


class RouterSummarizer:
    """Adapter: news summaries through the LLM router using the news agent's configured model."""

    def __init__(self, router: LLMRouter, cs: ConfigService):
        self.router, self.cs = router, cs

    @property
    def name(self) -> str:
        try:
            a = self.cs.get_value("agent", "news")
            return a.get("model") or "none"
        except Exception:
            return "none"

    async def summarize_news(self, headline: str, body: str | None, symbol: str | None):
        from app.llm.provider import SYSTEM, NewsSummary, _prompt

        a = self.cs.get_value("agent", "news")
        if not a.get("model"):
            return None
        res = await self.router.complete_json(a["model"], NewsSummary, SYSTEM, _prompt(headline, body, symbol),
                                              agent="news", purpose="news_summary")
        if not res.ok and a.get("fallback_model"):
            res = await self.router.complete_json(a["fallback_model"], NewsSummary, SYSTEM,
                                                  _prompt(headline, body, symbol), agent="news", purpose="news_summary")
        return NewsSummary(**res.data) if res.ok else None


def build_news_providers(cs: ConfigService, sf) -> tuple[list[NewsProvider], dict[str, dict]]:
    providers: list[NewsProvider] = []
    meta: dict[str, dict] = {}
    with sf() as s:
        rows = s.scalars(select(NewsProviderConfig).where(NewsProviderConfig.enabled.is_(True))).all()
        names = {x.symbol: x.name for x in s.scalars(select(Stock).where(Stock.is_index.is_(False))).all()}
    for r in rows:
        v = r.value or {}
        try:
            creds = cs.credentials("news_provider", r.name)
        except Exception:
            creds = {}
        if r.provider_type in ("nse_rss", "bse_rss"):
            p = NseRssProvider(v.get("feeds") or None, name=r.name, source_label="NSE" if r.provider_type == "nse_rss" else "BSE")
            if r.provider_type == "bse_rss" and not v.get("feeds"):
                from app.news.providers import BSE_FEEDS

                p.feeds = BSE_FEEDS
        elif r.provider_type == "licensed_rss":
            p = NseRssProvider({"feed": v["url"]}, name=r.name, source_label=v.get("source_name") or "licensed feed")
        elif r.provider_type == "marketaux":
            if not creds.get("api_token"):
                log.warning("news provider %s enabled without api_token; skipped", r.name)
                continue
            p = MarketauxProvider(creds["api_token"])
            p.name = r.name
            p.health.name = r.name
        elif r.provider_type == "mock":
            p = MockNewsProvider(names)
            p.name = r.name
            p.health.name = r.name
        else:
            continue
        p.is_mock = not NEWS_TYPES[r.provider_type]["is_real"]
        p.health.is_mock = p.is_mock
        providers.append(p)
        meta[r.name] = {"role": v.get("role", "supplementary"), "poll_seconds": v.get("poll_seconds", 60),
                        "provider_type": r.provider_type}
    return providers, meta


def build_container(settings: Settings) -> Container:
    sf = session_factory()
    kv = KeyValueStore(settings.redis_url)
    bus = EventBus(kv if kv.backend == "redis" else None)
    cal = get_calendar(settings.data_dir)
    engine_ref: dict = {}
    cs = ConfigService(sf, engine_state=lambda: engine_ref["e"].status() if "e" in engine_ref else {"state": "STOPPED"})
    try:
        cal.load_config(cs.get_value("system", "market_calendar"))
    except Exception:
        log.exception("market calendar config not loaded; using CSV seed")
    router = LLMRouter(sf)
    notifier = Notifier(cs)
    sent_row = None
    try:
        sent_row = next((m for m in cs.list("ai_model") if m["kind"] == "sentiment" and m["is_default"] and m["enabled"]), None)
    except Exception:
        pass
    sentiment = SentimentAnalyzer(bool(sent_row), model_id=(sent_row or {}).get("value", {}).get("model_id", "ProsusAI/finbert"))
    providers, meta = build_news_providers(cs, sf)
    news = NewsService(sf, providers, sentiment, RouterSummarizer(router, cs), bus, settings.news_poll_seconds)
    news.meta = meta
    news.on_status = lambda name, ok, err: _safe(cs.record_status, "news_provider", name, ok, None, err)
    try:
        news.summary_impact_threshold = cs.get_value("agent", "news")["params"]["summarize_min_impact"]
    except Exception:
        pass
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

    engine = TradingEngine(settings, sf, bus, kv, news, cal, on_day_closed=on_day_closed, config_service=cs,
                           llm=router, notifier=notifier)
    engine_ref["e"] = engine
    c = Container(settings, kv, bus, cal, news, engine, validation, cs, router, notifier)

    def on_change(domain: str, name: str) -> None:
        if domain == "system" and name == "logging":
            logging.getLogger().setLevel(cs.get_value("system", "logging")["level"])
        elif domain == "system" and name == "market_calendar":
            cal.load_config(cs.get_value("system", "market_calendar"))
        elif domain == "system" and name == "websocket":
            c.ws_settings = cs.get_value("system", "websocket")
        elif domain == "news_provider":
            news.set_providers(*build_news_providers(cs, sf))
        elif domain == "agent" and name == "news":
            news.summary_impact_threshold = cs.get_value("agent", "news")["params"]["summarize_min_impact"]
        elif domain == "universe" or (domain == "strategy"):
            news.load_mapper()
        bus.publish("config", {"domain": domain, "name": name})

    cs.listeners.append(on_change)
    try:
        c.ws_settings = cs.get_value("system", "websocket")
        logging.getLogger().setLevel(cs.get_value("system", "logging")["level"])
    except Exception:
        pass
    return c


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:
        log.debug("status record failed", exc_info=True)
