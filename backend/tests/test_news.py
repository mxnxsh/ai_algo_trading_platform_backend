from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.database.session import init_db, session_factory
from app.news.classifier import classify, impact_score
from app.news.providers import (
    MarketauxProvider,
    MockNewsProvider,
    NewsProvider,
    NseRssProvider,
    RawArticle,
    parse_pub_date,
    parse_rss,
)
from app.news.sentiment import lexicon_sentiment
from app.news.service import NewsService
from app.news.symbol_mapper import StockAlias, SymbolMapper

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Infosys Limited</title><description>Outcome of Board Meeting - financial results for Q3</description>
<link>https://nsearchives.nseindia.com/a.pdf</link><pubDate>Fri, 18 Dec 2026 10:05:00 +0530</pubDate></item>
<item><title>Reliance Industries Limited</title><description>Analysts/Institutional Investor Meet</description>
<link>https://nsearchives.nseindia.com/b.pdf</link><pubDate>18-Dec-2026 11:00:00</pubDate></item>
<item><title>No Date Ltd</title><description>x</description></item>
</channel></rss>"""


@pytest.fixture
def db():
    init_db("sqlite:///:memory:")
    return session_factory()


def test_pub_date_parsing():
    a = parse_pub_date("Fri, 18 Dec 2026 10:05:00 +0530")
    assert a == datetime(2026, 12, 18, 4, 35, tzinfo=UTC)
    b = parse_pub_date("18-Dec-2026 11:00:00")  # naive -> IST
    assert b == datetime(2026, 12, 18, 5, 30, tzinfo=UTC)
    assert parse_pub_date("garbage") is None


def test_rss_parsing_drops_items_without_timestamp():
    items, dropped = parse_rss(RSS, "nse_rss")
    assert len(items) == 2 and dropped == 1
    assert "financial results" in items[0].headline.lower()


def test_rss_parser_rejects_entity_expansion():
    evil = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>'
    with pytest.raises(Exception):
        parse_rss(evil, "nse_rss")


def test_lexicon_sentiment_and_negation():
    assert lexicon_sentiment("Company bags large order, profit surges").label == "positive"
    assert lexicon_sentiment("SEBI penalty and fraud probe").label == "negative"
    assert lexicon_sentiment("Board meeting scheduled").label == "neutral"
    assert lexicon_sentiment("no penalty imposed").label != "negative"


def test_classifier_and_impact():
    assert classify("Infosys Q3 results: net profit rises") == "earnings"
    assert classify("SEBI issues show-cause notice") == "regulatory"
    assert classify("L&T bags order worth Rs 2,000 crore") == "order_win"
    assert classify("RBI keeps repo rate unchanged, inflation eases") == "macroeconomic"
    assert impact_score("Trading window closure intimation", "corporate_announcement", "neutral", 0.5) <= 0.15
    assert impact_score("auditor resigns amid fraud", "management_change", "negative", 0.8) >= 0.9


def test_symbol_mapper():
    m = SymbolMapper([StockAlias("INFY", "Infosys Ltd", ["infosys"]), StockAlias("LT", "Larsen & Toubro Ltd", ["l&t"]),
                      StockAlias("ITC", "ITC Ltd", ["itc limited"])])
    assert m.extract("Infosys Limited - Outcome of board meeting") == ["INFY"]
    assert m.extract("L&T wins order") == ["LT"]
    assert m.extract("NSE: ITC shares rise") == ["ITC"]
    assert m.extract("Results LTD season") == []          # 'LTD' is not the LT ticker
    assert m.extract("random", hinted=["INFY.NS"]) == ["INFY"]


async def test_service_ingest_dedupe_query(db):
    svc = NewsService(session_factory(), [])
    pub = datetime(2026, 12, 18, 4, 35, tzinfo=UTC)
    arts = [RawArticle("nse_rss", "Infosys Limited - Outcome of Board Meeting - financial results", pub, "u1"),
            RawArticle("marketaux", "Infosys Limited - outcome of board meeting - Financial Results!", pub, "u2"),
            RawArticle("nse_rss", "RBI hikes repo rate by 25 bps; inflation concern", pub, "u3")]
    n = await svc.ingest(arts, now=pub + timedelta(minutes=3))
    assert n == 2 and svc.stats["duplicates"] == 1
    res = svc.query("INFY", pub + timedelta(minutes=10), 24, status_override="AVAILABLE")
    cats = {r.event_category for r in res.records}
    assert "earnings" in cats and "macroeconomic" in cats  # market-wide macro news included
    r0 = [r for r in res.records if r.event_category == "earnings"][0]
    assert r0.published_at == pub and r0.ingested_at == pub + timedelta(minutes=3)
    # nothing before publication time
    early = svc.query("INFY", pub - timedelta(minutes=1), 24, status_override="AVAILABLE")
    assert early.records == []


class FailingProvider(NewsProvider):
    name = "failing"

    async def fetch(self, since):
        raise ConnectionError("down")


async def test_provider_status_unavailable_when_disconnected(db):
    svc = NewsService(session_factory(), [FailingProvider()])
    await svc.poll_once()
    assert svc.provider_status() == "UNAVAILABLE"
    assert "down" in svc.health()["providers"][0]["last_error"]


async def test_mock_provider_is_labelled(db):
    p = MockNewsProvider({"INFY": "Infosys"}, seed=3)
    p.rng.random = lambda: 0.0
    items = await p.fetch(None)
    assert items and all(i.is_mock and i.headline.startswith("[MOCK]") for i in items)


async def test_nse_rss_provider_with_transport():
    def handler(req):
        return httpx.Response(200, text=RSS)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    p = NseRssProvider({"a": "https://example.test/rss"}, client=client)
    items = await p.fetch(None)
    assert len(items) == 2 and p.health.dropped_no_timestamp == 1 and p.health.last_success


async def test_marketaux_provider_parsing_and_auth_failure():
    body = {"data": [{"uuid": "x", "title": "Infosys wins deal", "url": "https://n", "source": "src",
                      "published_at": "2026-12-18T04:00:00.000000Z", "entities": [{"symbol": "INFY.NS", "exchange": "NSE"}]}]}
    ok = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    items = await MarketauxProvider("t", client=ok).fetch(None)
    assert items[0].symbols_hint == ["INFY"] and items[0].published_at.tzinfo is not None
    bad = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    with pytest.raises(ConnectionError):
        await MarketauxProvider("t", client=bad).fetch(None)
