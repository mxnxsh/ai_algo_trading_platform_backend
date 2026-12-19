"""Command-line backtests on data/historical/*.csv (or synthetic data for engine checks).

    python scripts/run_backtest.py --symbols RELIANCE,INFY,NIFTY50 --kind comparative
    python scripts/run_backtest.py --symbols RELIANCE,NIFTY50 --kind split
    python scripts/run_backtest.py --symbols RELIANCE,NIFTY50 --kind walk_forward --train 20 --test 5
    python scripts/run_backtest.py --synthetic 20 --kind single      # SYNTHETIC: engine mechanics only

Writes a JSON report to data/exports/.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import pandas as pd  # noqa: E402

from app.backtesting import engine as be  # noqa: E402
from app.core.clock import lenient_calendar  # noqa: E402
from app.core.trading_config import TradingConfig  # noqa: E402
from app.market_data.csv_provider import CsvHistoricalProvider  # noqa: E402
from app.market_data.mock_provider import generate_synthetic_history  # noqa: E402


def summary(m: dict) -> dict:
    return {k: m.get(k) for k in ("trades", "win_rate", "win_rate_ci95", "net_pnl", "charges", "profit_factor",
                                  "expectancy", "expectancy_ci95", "max_drawdown_pct", "sharpe", "sample_note")}


async def run(a) -> dict:
    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    if a.synthetic:
        days = [d.date() for d in pd.bdate_range(end=date(2026, 12, 18), periods=a.synthetic)]
        frames, source = generate_synthetic_history(syms, days, seed=7), "synthetic"
    else:
        prov = CsvHistoricalProvider(ROOT / "data" / "historical", lenient_calendar())
        frames = {s: prov.get_candles(s, date(2000, 1, 1), date(2100, 1, 1)) for s in syms if s in prov.available_symbols()}
        source = "csv"
        if not frames:
            raise SystemExit("no CSV files found in data/historical for the requested symbols")
    tc = TradingConfig()
    if a.zero_brokerage:
        tc.execution.brokerage_model = "zero"
    cfg = be.BacktestConfig(symbols=syms, data_source=source, variant=a.variant, trading_config=tc,
                            strategy_code=a.strategy, news_unavailable_policy=a.news_policy)
    out: dict = {"data_source": source, "symbols": syms, "kind": a.kind, "generated_at": datetime.now(UTC).isoformat()}
    if source == "synthetic":
        out["warning"] = "SYNTHETIC DATA: results test the engine only and say nothing about real markets"
    if a.kind == "single":
        r = await be.run_backtest(cfg, frames)
        out.update(metrics=r.metrics, agent_stats=r.agent_stats, notes=r.notes)
        print(json.dumps(summary(r.metrics), indent=2, default=str))
    elif a.kind == "comparative":
        res = await be.run_comparative(cfg, frames)
        out["variants"] = {v: {"metrics": r.metrics, "agent_stats": r.agent_stats, "notes": r.notes} for v, r in res.items()}
        for v, r in res.items():
            print(v, json.dumps(summary(r.metrics), default=str))
    elif a.kind == "split":
        out["splits"] = await be.run_split_backtests(cfg, frames)
        for k, v in out["splits"].items():
            print(k, json.dumps(summary(v.get("metrics", {})), default=str))
    else:
        out["walk_forward"] = await be.run_walk_forward(cfg, frames, a.train, a.test)
        print(json.dumps(summary(out["walk_forward"]["out_of_sample_metrics"]), indent=2, default=str))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="RELIANCE,HDFCBANK,INFY,NIFTY50")
    ap.add_argument("--kind", choices=["single", "comparative", "split", "walk_forward"], default="single")
    ap.add_argument("--variant", choices=list("ABCD"), default="D")
    ap.add_argument("--strategy", default="VWAP_PULLBACK")
    ap.add_argument("--news-policy", default="allow", choices=["allow", "allow_reduced_size", "reject"])
    ap.add_argument("--synthetic", type=int, default=0, help="use N synthetic days instead of CSV")
    ap.add_argument("--zero-brokerage", action="store_true")
    ap.add_argument("--train", type=int, default=20)
    ap.add_argument("--test", type=int, default=5)
    a = ap.parse_args()
    out = asyncio.run(run(a))
    path = ROOT / "data" / "exports" / f"backtest_{a.kind}_{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=2, default=str))
    print(f"report: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
