"""News providers.

- NseRssProvider: official NSE public RSS feeds (corporate announcements, financial results).
- MarketauxProvider: licensed news API (https://www.marketaux.com), requires MARKETAUX_API_TOKEN.
- MockNewsProvider: clearly-labelled MOCK headlines for development only (is_mock=True).

A provider never invents a publication time. Items without a parseable publication timestamp
are dropped and counted.
"""
from __future__ import annotations

import abc
import email.utils
import logging
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from app.core.clock import IST

log = logging.getLogger(__name__)

NSE_FEEDS = {
    "nse_announcements": "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
    "nse_financial_results": "https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml",
}
BSE_FEEDS = {
    "bse_announcements": "https://www.bseindia.com/data/xml/announcements.xml",
}
USER_AGENT = "ai-algo-trading-research/0.1 (paper-trading research; contact: admin)"


@dataclass
class RawArticle:
    provider: str
    headline: str
    published_at: datetime          # tz-aware UTC, from the source
    url: str | None = None
    body: str | None = None
    source_name: str | None = None
    external_id: str | None = None
    symbols_hint: list[str] = field(default_factory=list)
    is_mock: bool = False
    raw: dict = field(default_factory=dict)


@dataclass
class ProviderHealth:
    name: str
    is_mock: bool
    last_success: datetime | None = None
    last_error: str | None = None
    last_attempt: datetime | None = None
    items_last_fetch: int = 0
    dropped_no_timestamp: int = 0

    def to_dict(self) -> dict:
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in self.__dict__.items()}


class NewsProvider(abc.ABC):
    name: str
    is_mock: bool = False

    def __init__(self) -> None:
        self.health = ProviderHealth(self.name, self.is_mock)

    @abc.abstractmethod
    async def fetch(self, since: datetime | None) -> list[RawArticle]: ...


def parse_pub_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            return (dt if dt.tzinfo else dt.replace(tzinfo=IST)).astimezone(UTC)
    except (TypeError, ValueError):
        pass
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            dt = datetime.strptime(s, fmt)
            return (dt if dt.tzinfo else dt.replace(tzinfo=IST)).astimezone(UTC)
        except ValueError:
            continue
    return None


def parse_rss(xml_text: str, provider: str, source: str = "NSE") -> tuple[list[RawArticle], int]:
    from defusedxml import ElementTree as ET  # safe against XML bombs / XXE

    root = ET.fromstring(xml_text)
    out, dropped = [], 0
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip() or None
        pub = parse_pub_date(item.findtext("pubDate"))
        if not title or pub is None:
            dropped += 1
            continue
        out.append(RawArticle(provider, f"{title} - {desc}"[:1000] if desc else title, pub, link, desc or None,
                              source, external_id=link or None))
    return out, dropped


class NseRssProvider(NewsProvider):
    """Official exchange RSS feeds (NSE by default; also used for BSE and licensed feeds)."""

    name = "nse_rss"
    source_label = "NSE"

    def __init__(self, feeds: dict[str, str] | None = None, client: httpx.AsyncClient | None = None,
                 name: str | None = None, source_label: str | None = None):
        if name:
            self.name = name
        if source_label:
            self.source_label = source_label
        super().__init__()
        self.feeds = feeds or NSE_FEEDS
        self._client = client

    async def fetch(self, since: datetime | None) -> list[RawArticle]:
        self.health.last_attempt = datetime.now(UTC)
        out: list[RawArticle] = []
        errors = []
        client = self._client or httpx.AsyncClient(timeout=15.0, headers={"User-Agent": USER_AGENT},
                                                   follow_redirects=True)
        try:
            for name, url in self.feeds.items():
                try:
                    r = await client.get(url)
                    r.raise_for_status()
                    items, dropped = parse_rss(r.text, self.name, self.source_label)
                    self.health.dropped_no_timestamp += dropped
                    out.extend(i for i in items if since is None or i.published_at > since - timedelta(minutes=5))
                except Exception as e:
                    errors.append(f"{name}: {type(e).__name__}")
        finally:
            if self._client is None:
                await client.aclose()
        if errors and len(errors) == len(self.feeds):
            self.health.last_error = "; ".join(errors)
            raise ConnectionError(self.health.last_error)
        self.health.last_error = "; ".join(errors) or None
        self.health.last_success = datetime.now(UTC)
        self.health.items_last_fetch = len(out)
        return out


class MarketauxProvider(NewsProvider):
    """https://api.marketaux.com/v1/news/all (documented public API; licence/terms apply)."""

    name = "marketaux"
    URL = "https://api.marketaux.com/v1/news/all"

    def __init__(self, api_token: str, client: httpx.AsyncClient | None = None):
        super().__init__()
        self.api_token = api_token
        self._client = client

    async def fetch(self, since: datetime | None) -> list[RawArticle]:
        self.health.last_attempt = datetime.now(UTC)
        params = {"countries": "in", "language": "en", "filter_entities": "true", "api_token": self.api_token,
                  "limit": 50}
        if since:
            params["published_after"] = since.strftime("%Y-%m-%dT%H:%M:%S")
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            r = await client.get(self.URL, params=params)
            if r.status_code in (401, 402, 403):
                raise PermissionError(f"marketaux auth/plan error {r.status_code}")
            r.raise_for_status()
            data = r.json().get("data", [])
        except Exception as e:
            self.health.last_error = type(e).__name__
            raise ConnectionError(f"marketaux: {type(e).__name__}") from e
        finally:
            if self._client is None:
                await client.aclose()
        out = []
        for d in data:
            pub = parse_pub_date(d.get("published_at"))
            if pub is None or not d.get("title"):
                self.health.dropped_no_timestamp += 1
                continue
            syms = [e.get("symbol", "") for e in d.get("entities") or [] if e.get("exchange") in ("NSE", None)]
            out.append(RawArticle(self.name, d["title"], pub, d.get("url"), d.get("description"),
                                  d.get("source"), d.get("uuid"), [s.split(".")[0] for s in syms if s]))
        self.health.last_error = None
        self.health.last_success = datetime.now(UTC)
        self.health.items_last_fetch = len(out)
        return out


class MockNewsProvider(NewsProvider):
    """MOCK headlines. Labelled [MOCK] and is_mock=True everywhere. Never use in validation."""

    name = "mock"
    is_mock = True
    TEMPLATES = [
        ("{name} bags order worth Rs 1,200 crore", "positive"),
        ("{name} Q3 net profit rises 14% YoY", "positive"),
        ("{name} receives show-cause notice from SEBI", "negative"),
        ("{name} board meeting intimation for dividend", "neutral"),
        ("{name} CFO resigns citing personal reasons", "negative"),
        ("{name} trading window closure intimation", "neutral"),
    ]

    def __init__(self, names: dict[str, str], seed: int = 1, clock=None):
        super().__init__()
        self.names = names
        self.rng = random.Random(seed)
        self.clock = clock

    async def fetch(self, since: datetime | None) -> list[RawArticle]:
        now = self.clock.now() if self.clock else datetime.now(UTC)
        self.health.last_attempt = now
        out = []
        if self.rng.random() < 0.3:
            sym = self.rng.choice(list(self.names))
            tpl, _ = self.rng.choice(self.TEMPLATES)
            out.append(RawArticle(self.name, "[MOCK] " + tpl.format(name=self.names[sym]),
                                  now - timedelta(minutes=self.rng.randint(0, 20)), None, None, "MOCK",
                                  f"mock-{now.timestamp()}-{sym}", [sym], is_mock=True))
        self.health.last_success = now
        self.health.items_last_fetch = len(out)
        return out
