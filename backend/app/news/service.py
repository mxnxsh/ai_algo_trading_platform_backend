"""News Intelligence Service: ingest → dedupe → map symbols → sentiment → classify → impact → store."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from app.agents.context import NewsQueryResult, NewsRecord
from app.core.clock import as_db, from_db
from app.database.models import NewsArticle, NewsSentiment, Stock
from app.news.classifier import classify, impact_score
from app.news.providers import NewsProvider, RawArticle
from app.news.sentiment import SentimentAnalyzer
from app.news.symbol_mapper import StockAlias, SymbolMapper

log = logging.getLogger(__name__)
MARKET_WIDE = {"macroeconomic"}


def content_hash(headline: str) -> str:
    norm = re.sub(r"[^a-z0-9]+", " ", headline.lower().replace("[mock]", "")).strip()[:300]
    return hashlib.sha256(norm.encode()).hexdigest()


class NewsService:
    def __init__(self, session_factory, providers: list[NewsProvider], sentiment: SentimentAnalyzer | None = None,
                 llm=None, bus=None, poll_seconds: int = 60, summary_impact_threshold: float = 0.6):
        self.sf = session_factory
        self.providers = providers
        self.sentiment = sentiment or SentimentAnalyzer(use_finbert=False)
        self.llm = llm
        self.bus = bus
        self.poll_seconds = poll_seconds
        self.summary_impact_threshold = summary_impact_threshold
        self.mapper: SymbolMapper | None = None
        # provider name -> {"role": primary|fallback|supplementary, "poll_seconds": int}
        self.meta: dict[str, dict] = {}
        self._next_due: dict[str, float] = {}
        self.on_status = None  # callback(provider_name, ok, error) -> persists provider status
        self._stock_ids: dict[str, int] = {}
        self._task: asyncio.Task | None = None
        self.stats = {"ingested": 0, "duplicates": 0, "unmapped": 0, "polls": 0}

    # ---------------------------------------------------------------- setup
    def load_mapper(self) -> None:
        with self.sf() as s:
            stocks = s.scalars(select(Stock).where(Stock.is_active.is_(True))).all()
            self._stock_ids = {st.symbol: st.id for st in stocks}
            self.mapper = SymbolMapper([StockAlias(st.symbol, st.name, st.aliases or []) for st in stocks
                                        if not st.is_index])

    # ---------------------------------------------------------------- ingestion
    async def ingest(self, articles: list[RawArticle], now: datetime | None = None) -> int:
        if self.mapper is None:
            self.load_mapper()
        now = now or datetime.now(UTC)
        new = 0
        for a in articles:
            h = content_hash(a.headline)
            text = f"{a.headline}. {a.body or ''}"
            symbols = self.mapper.extract(text, a.symbols_hint)
            sent = self.sentiment.analyze(a.headline if not a.body else f"{a.headline}. {a.body[:500]}")
            cat = classify(text)
            impact = impact_score(text, cat, sent.label, sent.confidence)
            summary, summary_model = None, None
            if self.llm is not None and impact >= self.summary_impact_threshold and getattr(self.llm, "name", "none") != "none":
                res = await self.llm.summarize_news(a.headline, a.body, symbols[0] if symbols else None)
                if res is not None:
                    summary, summary_model = f"{res.summary} Key risk: {res.key_risk}", self.llm.name
            with self.sf() as s:
                if s.scalar(select(NewsArticle.id).where(NewsArticle.content_hash == h)) is not None:
                    self.stats["duplicates"] += 1
                    continue
                art = NewsArticle(provider=a.provider, external_id=(a.external_id or "")[:256] or None, content_hash=h,
                                  url=a.url, headline=a.headline[:1024], body=a.body, source_name=a.source_name,
                                  published_at=as_db(a.published_at), ingested_at=as_db(now), is_mock=a.is_mock,
                                  symbols=symbols, event_category=cat, raw=a.raw or None)
                s.add(art)
                try:
                    s.flush()
                except IntegrityError:
                    s.rollback()
                    self.stats["duplicates"] += 1
                    continue
                targets = [self._stock_ids.get(sym) for sym in symbols if sym in self._stock_ids]
                if not targets:
                    self.stats["unmapped"] += 1
                    if cat in MARKET_WIDE:
                        targets = [None]
                for sid in targets:
                    s.add(NewsSentiment(article_id=art.id, stock_id=sid, sentiment=sent.label,
                                        confidence=sent.confidence, model=sent.model, impact_score=impact,
                                        event_category=cat, summary=summary, summary_model=summary_model))
                s.commit()
                new += 1
                self.stats["ingested"] += 1
                if self.bus:
                    self.bus.publish("news", {"id": art.id, "headline": art.headline, "symbols": symbols,
                                              "sentiment": sent.label, "impact": impact, "category": cat,
                                              "published_at": a.published_at.isoformat(), "is_mock": a.is_mock,
                                              "url": a.url})
        return new

    def set_providers(self, providers: list[NewsProvider], meta: dict[str, dict]) -> None:
        """Hot-reload the provider set from news_providers configuration."""
        old = {p.name: p.health for p in self.providers}
        for p in providers:
            if p.name in old:
                p.health = old[p.name]
        self.providers, self.meta = providers, meta
        self._next_due = {k: v for k, v in self._next_due.items() if k in meta}

    def _role(self, p: NewsProvider) -> str:
        return self.meta.get(p.name, {}).get("role", "supplementary")

    def _healthy(self, p: NewsProvider, now: datetime) -> bool:
        poll = self.meta.get(p.name, {}).get("poll_seconds", self.poll_seconds)
        window = timedelta(seconds=max(180, 3 * poll))
        return bool(p.health.last_success and now - p.health.last_success <= window and not p.health.last_error)

    async def _poll(self, p: NewsProvider) -> int:
        since = p.health.last_success - timedelta(hours=1) if p.health.last_success else None
        try:
            items = await p.fetch(since)
            n = await self.ingest(items)
            if self.on_status:
                self.on_status(p.name, True, None)
            return n
        except Exception as e:
            p.health.last_error = f"{type(e).__name__}: {e}"[:300]
            log.warning("news provider %s failed: %s", p.name, p.health.last_error)
            if self.on_status:
                self.on_status(p.name, False, p.health.last_error)
            return 0

    async def poll_once(self, force: bool = True) -> int:
        """Poll due providers. The fallback provider is polled only while the primary is failing."""
        import time as _t

        total = 0
        self.stats["polls"] += 1
        now_m = _t.monotonic()
        now = datetime.now(UTC)
        primary = [p for p in self.providers if self._role(p) == "primary"]
        primary_ok = all(self._healthy(p, now) for p in primary) if primary else False
        for p in self.providers:
            role = self._role(p)
            if role == "fallback" and primary_ok:
                continue
            if not force and self._next_due.get(p.name, 0) > now_m:
                continue
            self._next_due[p.name] = now_m + self.meta.get(p.name, {}).get("poll_seconds", self.poll_seconds)
            total += await self._poll(p)
        if primary and not any(self._healthy(p, datetime.now(UTC)) for p in primary):
            for p in self.providers:
                if self._role(p) == "fallback" and (force or self._next_due.get(p.name, 0) <= now_m):
                    self._next_due[p.name] = now_m + self.meta.get(p.name, {}).get("poll_seconds", self.poll_seconds)
                    total += await self._poll(p)
        return total

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once(force=False)
            except Exception:  # pragma: no cover
                log.exception("news poll loop error")
            await asyncio.sleep(5)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    # ---------------------------------------------------------------- health / query
    def provider_status(self, now: datetime | None = None) -> str:
        now = now or datetime.now(UTC)
        if not self.providers:
            return "UNAVAILABLE"
        healthy = [p for p in self.providers if self._healthy(p, now)]
        if not healthy:
            return "UNAVAILABLE"
        core = [p for p in self.providers if self._role(p) != "fallback"]
        if all(p in healthy for p in core):
            return "AVAILABLE"
        return "DEGRADED"

    def health(self) -> dict:
        return {"status": self.provider_status(), "sentiment_model": self.sentiment.model_name,
                "finbert_error": self.sentiment.finbert_error, "llm": getattr(self.llm, "name", "none"),
                "providers": [{**p.health.to_dict(), **self.meta.get(p.name, {})} for p in self.providers],
                "stats": self.stats}

    def query(self, symbol: str, as_of: datetime, lookback_hours: int, status_override: str | None = None) -> NewsQueryResult:
        status = status_override or self.provider_status()
        sid = self._stock_ids.get(symbol)
        lo = as_db(as_of - timedelta(hours=lookback_hours))
        hi = as_db(as_of)
        with self.sf() as s:
            q = (select(NewsSentiment, NewsArticle).join(NewsArticle, NewsSentiment.article_id == NewsArticle.id)
                 .where(NewsArticle.published_at >= lo, NewsArticle.published_at <= hi)
                 .where(or_(NewsSentiment.stock_id == sid, NewsSentiment.stock_id.is_(None)))
                 .order_by(NewsArticle.published_at.desc()).limit(50))
            rows = s.execute(q).all()
        recs = [NewsRecord(a.id, symbol if ns.stock_id == sid else None, a.headline, ns.sentiment, ns.confidence,
                           ns.model, ns.event_category, ns.impact_score, from_db(a.published_at),
                           from_db(a.ingested_at), a.url, a.source_name, a.is_mock, ns.summary) for ns, a in rows]
        return NewsQueryResult(status, recs)
