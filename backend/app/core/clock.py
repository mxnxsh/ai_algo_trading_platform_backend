"""Time handling: IST trading logic, UTC storage, NSE calendar and a swappable clock."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_ist(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime: attach a timezone before converting")
    return dt.astimezone(UTC)


def as_db(dt: datetime | None) -> datetime | None:
    """DB stores naive UTC (MySQL DATETIME has no tz)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def from_db(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


class Clock:
    def now(self) -> datetime:
        return utcnow()

    def now_ist(self) -> datetime:
        return to_ist(self.now())

    @property
    def simulated(self) -> bool:
        return False


class SimulatedClock(Clock):
    """Clock driven by data timestamps (replay and backtests)."""

    def __init__(self, start: datetime):
        self._now = to_utc(start)

    def now(self) -> datetime:
        return self._now

    def set(self, dt: datetime) -> None:
        dt = to_utc(dt)
        if dt < self._now:
            raise ValueError(f"simulated clock cannot go backwards: {dt} < {self._now}")
        self._now = dt

    @property
    def simulated(self) -> bool:
        return True


class CalendarNotLoadedError(RuntimeError):
    pass


@dataclass(frozen=True)
class SessionWindow:
    day: date
    open_ist: datetime
    close_ist: datetime


class MarketCalendar:
    """NSE equity calendar loaded from an official-list CSV.

    Strict by design: if the year of a date is not loaded, we refuse to guess and raise
    CalendarNotLoadedError so the engine does not trade on an unknown holiday.
    """

    def __init__(self, holidays: dict[date, str], special: dict[date, tuple[time, time]], years: set[int]):
        self.holidays = holidays
        self.special = special
        self.years = years

    @classmethod
    def from_csv(cls, path: Path) -> "MarketCalendar":
        holidays: dict[date, str] = {}
        special: dict[date, tuple[time, time]] = {}
        years: set[int] = set()
        if path.exists():
            with path.open(newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    d = date.fromisoformat(row["date"].strip())
                    years.add(d.year)
                    if row["kind"].strip() == "holiday":
                        holidays[d] = row["description"]
                    elif row["kind"].strip() == "special_session":
                        special[d] = (time.fromisoformat(row["open_time"]), time.fromisoformat(row["close_time"]))
        return cls(holidays, special, years)

    def load_config(self, value: dict) -> None:
        """Replace contents in place from the `market_calendar` system configuration."""
        holidays: dict[date, str] = {}
        special: dict[date, tuple[time, time]] = {}
        for h in value.get("holidays", []):
            d = date.fromisoformat(str(h["date"]))
            if h.get("kind") == "special_session":
                special[d] = (time.fromisoformat(str(h["open_time"])), time.fromisoformat(str(h["close_time"])))
            else:
                holidays[d] = h.get("description", "")
        self.holidays, self.special = holidays, special
        self.years = set(int(y) for y in value.get("confirmed_years", []))

    def ensure_loaded(self, d: date) -> None:
        if d.year not in self.years:
            raise CalendarNotLoadedError(
                f"NSE holiday calendar for {d.year} is not confirmed. Add the official list in "
                f"System Settings > Market calendar before trading on {d}."
            )

    def is_loaded(self, d: date) -> bool:
        return d.year in self.years

    def is_trading_day(self, d: date) -> bool:
        self.ensure_loaded(d)
        if d in self.special:
            return True
        if d.weekday() >= 5:
            return False
        return d not in self.holidays

    def session(self, d: date) -> SessionWindow | None:
        if not self.is_trading_day(d):
            return None
        o, c = self.special.get(d, (MARKET_OPEN, MARKET_CLOSE))
        return SessionWindow(d, datetime.combine(d, o, IST), datetime.combine(d, c, IST))

    def is_market_open(self, dt: datetime) -> bool:
        ist = to_ist(dt)
        s = self.session(ist.date())
        return bool(s and s.open_ist <= ist < s.close_ist)

    def trading_days_between(self, start: date, end: date) -> list[date]:
        out, d = [], start
        while d <= end:
            if self.is_loaded(d) and self.is_trading_day(d):
                out.append(d)
            d += timedelta(days=1)
        return out


_calendar: MarketCalendar | None = None


def get_calendar(data_dir: Path | None = None) -> MarketCalendar:
    global _calendar
    if _calendar is None:
        from app.core.config import get_settings

        base = data_dir or get_settings().data_dir
        _calendar = MarketCalendar.from_csv(Path(base) / "calendar" / "nse_holidays.csv")
    return _calendar


def lenient_calendar() -> MarketCalendar:
    """Weekday-only calendar for synthetic/backtest data outside loaded years. Never used for paper trading."""

    class _Lenient(MarketCalendar):
        def ensure_loaded(self, d: date) -> None:  # noqa: D401
            return None

    base = get_calendar()
    return _Lenient(base.holidays, base.special, base.years)
