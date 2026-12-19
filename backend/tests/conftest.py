import os
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("NEWS_PROVIDERS", "mock")
os.environ.setdefault("LLM_PROVIDER", "none")
os.environ.setdefault("FINBERT_ENABLED", "false")
os.environ.setdefault("CSV_REPLAY_SPEED", "0")
os.environ.setdefault("DATA_DIR", str(ROOT.parent / "data"))


@pytest.fixture
def trading_days():
    # a block of 2026 weekdays without NSE holidays
    return [date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8, 9, 10, 11, 14)]


@pytest.fixture
def synthetic(trading_days):
    from app.market_data.mock_provider import generate_synthetic_history

    return generate_synthetic_history(["RELIANCE", "INFY", "NIFTY50"], trading_days, seed=11)
