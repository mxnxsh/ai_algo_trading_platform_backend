from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.analytics.metrics import TradeRow, compute_metrics, max_drawdown, wilson_ci
from app.analytics.ml_model import train_research_model
from app.backtesting.engine import (
    BacktestConfig,
    counterfactual_r,
    run_backtest,
    run_comparative,
    run_split_backtests,
    run_walk_forward,
    split_days,
)
from app.market_data.mock_provider import generate_synthetic_history

DAYS = [date(2026, 11, d) for d in (2, 3, 4, 5, 6, 9, 11, 12, 13, 16, 17, 18, 19, 20, 23, 25, 26, 27, 30)]


@pytest.fixture(scope="module")
def frames():
    return generate_synthetic_history(["RELIANCE", "INFY", "TCS", "SBIN", "NIFTY50"], DAYS, seed=5)


def test_wilson_and_drawdown():
    lo, hi = wilson_ci(70, 100)
    assert lo < 0.70 < hi and 0.6 < lo
    assert max_drawdown([100, 110, 99, 120, 108]) == (12, 10.0)


def test_metrics_profit_factor_and_expectancy():
    rows = [TradeRow("X", "LONG", 0, 0, 1, 1, 1, g, 1, g - 1, "TARGET", 5, 100) for g in (301, 301, -199)]
    m = compute_metrics(rows, 100_000)
    assert m["trades"] == 3 and m["wins"] == 2
    assert m["profit_factor"] == pytest.approx(600 / 200)
    assert m["expectancy"] == pytest.approx((300 + 300 - 200) / 3, abs=0.01)
    assert "insufficient sample" in m["sample_note"]


def test_split_is_chronological():
    s = split_days(DAYS)
    assert len(s["development"]) == 11 and s["development"][-1] < s["validation"][0] < s["out_of_sample"][0]


def test_counterfactual():
    idx = pd.date_range("2026-12-18 03:45", periods=4, freq="1min", tz="UTC")
    f = pd.DataFrame({"open": [100, 100, 101, 102], "high": [100, 101, 103, 103], "low": [99, 99.5, 100.5, 101],
                      "close": [100, 100.8, 102.8, 102.5]}, index=idx)
    assert counterfactual_r(f, 0, "LONG", 99.0, 102.0, 10) == pytest.approx(2.0)


async def test_backtest_runs_and_is_consistent(frames):
    cfg = BacktestConfig(symbols=["RELIANCE", "INFY", "TCS", "SBIN", "NIFTY50"], data_source="synthetic",
                         trade_start=DAYS[1])
    r = await run_backtest(cfg, frames)
    m = r.metrics
    assert m["reconciliation_issues"] == []
    assert r.agent_stats["candidates"] >= m["trades"]
    assert sum(r.agent_stats["decisions"].values()) >= r.agent_stats["candidates"]
    for t in r.trades:
        assert t["entry_at"] < t["exit_at"]
        assert t["charges"] > 0
        # no overnight positions
        assert pd.Timestamp(t["entry_at"]).tz_convert("Asia/Kolkata").date() == pd.Timestamp(t["exit_at"]).tz_convert("Asia/Kolkata").date()
        assert pd.Timestamp(t["exit_at"]).tz_convert("Asia/Kolkata").time() <= pd.Timestamp("15:30").time()
    # daily limits respected
    per_day = pd.Series([t["day"] for t in r.trades]).value_counts()
    assert per_day.empty or per_day.max() <= 8
    assert m["final_equity"] == pytest.approx(100_000 + m["net_pnl"], abs=0.05)


async def test_no_lookahead_future_data_does_not_change_past_trades(frames):
    cfg = BacktestConfig(symbols=["RELIANCE", "INFY", "NIFTY50"], data_source="synthetic", end=DAYS[8])
    a = await run_backtest(cfg, frames)
    # corrupt everything after DAYS[8]
    corrupt = {}
    for s, f in frames.items():
        g = f.copy()
        later = g.index.tz_convert("Asia/Kolkata").date > DAYS[8]
        g.loc[later, ["open", "high", "low", "close"]] *= 3
        corrupt[s] = g
    b = await run_backtest(cfg.model_copy(update={"end": None}), corrupt)
    early_b = [t for t in b.trades if date.fromisoformat(t["day"]) <= DAYS[8]]
    assert [(t["symbol"], t["entry_at"], t["net_pnl"]) for t in a.trades] == \
           [(t["symbol"], t["entry_at"], t["net_pnl"]) for t in early_b]


async def test_comparative_variants(frames):
    cfg = BacktestConfig(symbols=["RELIANCE", "INFY", "TCS", "NIFTY50"], data_source="synthetic", end=DAYS[6])
    res = await run_comparative(cfg, frames)
    assert set(res) == {"A", "B", "C", "D"}
    # more filters can only remove approvals relative to A on identical candidates (same first decision)
    assert res["A"].agent_stats["candidates"] == res["D"].agent_stats["candidates"]
    assert res["D"].agent_stats["decisions"].get("APPROVE", 0) <= res["A"].agent_stats["decisions"].get("APPROVE", 0) + 2


async def test_news_reject_policy_blocks_all_c_d(frames):
    cfg = BacktestConfig(symbols=["RELIANCE", "INFY", "NIFTY50"], data_source="synthetic", end=DAYS[5], variant="D",
                         news_unavailable_policy="reject")
    r = await run_backtest(cfg, frames)
    assert r.metrics["trades"] == 0
    assert r.agent_stats["decisions"].get("APPROVE", 0) == 0


async def test_split_and_walk_forward(frames):
    cfg = BacktestConfig(symbols=["RELIANCE", "INFY", "NIFTY50"], data_source="synthetic")
    sp = await run_split_backtests(cfg, frames)
    assert set(sp) == {"development", "validation", "out_of_sample"}
    wf = await run_walk_forward(cfg, frames, train_days=6, test_days=4,
                                param_grid=[{"target_rr": 2.5}, {"target_rr": 3.0}])
    assert wf["windows"] and all("test_metrics" in w for w in wf["windows"])


def test_ml_model_refuses_small_samples():
    assert train_research_model([])["status"] == "insufficient_data"


def test_ml_model_trains_on_enough_trades():
    rng = np.random.default_rng(0)
    trades = [{"side": "LONG", "net_pnl": float(rng.normal()), "entry_at": f"2026-01-01T00:{i:04d}",
               "features": {"rsi14": float(rng.uniform(40, 70)), "atr_pct": 0.2, "rel_volume": 1.5}} for i in range(150)]
    out = train_research_model(trades)
    assert out["status"] == "ok" and out["used_in_trading"] is False
