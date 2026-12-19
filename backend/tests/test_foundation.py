from datetime import UTC, date, datetime

import pytest

from app.core.clock import IST, CalendarNotLoadedError, MarketCalendar, SimulatedClock, get_calendar
from app.core.config import LiveTradingNotSupportedError, Settings
from app.core.logging import redact
from app.services.redis_client import KeyValueStore


def test_live_trading_cannot_be_enabled():
    with pytest.raises(LiveTradingNotSupportedError):
        Settings(live_trading_enabled=True)
    with pytest.raises(LiveTradingNotSupportedError):
        Settings(paper_trading_enabled=False)
    assert Settings().execution_mode == "PAPER"


def test_calendar_2026_holidays_and_special_session():
    cal = get_calendar()
    assert not cal.is_trading_day(date(2026, 1, 26))      # Republic Day
    assert not cal.is_trading_day(date(2026, 12, 25))     # Christmas
    assert not cal.is_trading_day(date(2026, 12, 19))     # Saturday
    assert cal.is_trading_day(date(2026, 12, 18))
    s = cal.session(date(2026, 2, 1))                     # Budget Sunday special session
    assert s is not None and s.close_ist.hour == 15 and s.close_ist.minute == 0


def test_calendar_refuses_unknown_year():
    cal = get_calendar()
    with pytest.raises(CalendarNotLoadedError):
        cal.is_trading_day(date(2027, 1, 4))


def test_market_open_window():
    cal = get_calendar()
    assert cal.is_market_open(datetime(2026, 12, 18, 9, 15, tzinfo=IST))
    assert not cal.is_market_open(datetime(2026, 12, 18, 15, 30, tzinfo=IST))
    assert not cal.is_market_open(datetime(2026, 12, 18, 9, 14, tzinfo=IST))


def test_simulated_clock_monotonic():
    c = SimulatedClock(datetime(2026, 12, 18, 4, 0, tzinfo=UTC))
    c.set(datetime(2026, 12, 18, 4, 1, tzinfo=UTC))
    with pytest.raises(ValueError):
        c.set(datetime(2026, 12, 18, 4, 0, tzinfo=UTC))


def test_redaction():
    s = redact("wss://api-feed.dhan.co?version=2&token=SECRET123&clientId=1")
    assert "SECRET123" not in s


def test_kv_store_memory_dedupe():
    kv = KeyValueStore(None)
    assert kv.set_if_absent("a", "1")
    assert not kv.set_if_absent("a", "1")
    assert kv.health()["backend"] == "memory"


def test_kv_store_redis_failure_degrades():
    class Broken:
        def set(self, *a, **k):
            raise ConnectionError("down")

        def ping(self):
            raise ConnectionError("down")

    kv = KeyValueStore(client=Broken())
    assert kv.backend == "redis"
    assert kv.set_if_absent("k", "v")          # degraded to memory, still works
    assert kv.backend.startswith("memory")
    assert not kv.set_if_absent("k", "v")


def test_kv_store_with_fakeredis():
    import fakeredis

    kv = KeyValueStore(client=fakeredis.FakeRedis(decode_responses=True))
    assert kv.set_if_absent("x", "1", 10)
    assert not kv.set_if_absent("x", "1", 10)
    assert kv.health()["ok"]


def test_calendar_csv_loader(tmp_path):
    p = tmp_path / "h.csv"
    p.write_text("date,kind,description,open_time,close_time,source\n2030-01-01,holiday,X,,,t\n")
    cal = MarketCalendar.from_csv(p)
    assert not cal.is_trading_day(date(2030, 1, 1))
    assert cal.is_trading_day(date(2030, 1, 2))
