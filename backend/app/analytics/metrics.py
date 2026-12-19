"""Performance metrics with explicit statistical uncertainty."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np


@dataclass
class TradeRow:
    symbol: str
    side: str
    entry_at: object
    exit_at: object
    quantity: int
    entry_price: float
    exit_price: float
    gross_pnl: float
    charges: float
    net_pnl: float
    exit_reason: str
    holding_minutes: float
    risk_amount: float | None = None
    regime: str | None = None
    strategy: str | None = None
    day: object = None


def wilson_ci(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = wins / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, centre - half), min(1.0, centre + half))


def bootstrap_mean_ci(x: np.ndarray, n_boot: int = 2000, seed: int = 0) -> tuple[float, float]:
    if len(x) < 2:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    means = rng.choice(x, size=(n_boot, len(x)), replace=True).mean(axis=1)
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def max_drawdown(equity: list[float]) -> tuple[float, float]:
    """Return (max drawdown in currency, max drawdown % of peak)."""
    peak, mdd, mdd_pct = -math.inf, 0.0, 0.0
    for e in equity:
        peak = max(peak, e)
        dd = peak - e
        if dd > mdd:
            mdd = dd
        if peak > 0:
            mdd_pct = max(mdd_pct, dd / peak * 100)
    return round(float(mdd), 2), round(float(mdd_pct), 3)


def sharpe_sortino(daily_returns: list[float]) -> tuple[float | None, float | None]:
    r = np.array(daily_returns, dtype=float)
    if len(r) < 5 or r.std(ddof=1) == 0:
        return None, None
    sharpe = r.mean() / r.std(ddof=1) * math.sqrt(252)
    down = r[r < 0]
    sortino = (r.mean() / down.std(ddof=1) * math.sqrt(252)) if len(down) > 1 and down.std(ddof=1) > 0 else None
    return round(float(sharpe), 3), (round(float(sortino), 3) if sortino is not None else None)


def compute_metrics(trades: list[TradeRow], initial_capital: float, daily_equity: list[tuple[object, float]] | None = None,
                    targets: dict | None = None) -> dict:
    targets = targets or {"win_rate": 0.70, "profit_factor": 1.5, "max_drawdown_pct": 10.0, "min_rr": 2.0}
    n = len(trades)
    net = np.array([t.net_pnl for t in trades], dtype=float)
    wins = int((net > 0).sum())
    losses = n - wins
    gross_win = float(net[net > 0].sum())
    gross_loss = float(-net[net <= 0].sum())
    pf = (gross_win / gross_loss) if gross_loss > 0 else (math.inf if gross_win > 0 else None)
    wr = wins / n if n else None
    lo, hi = wilson_ci(wins, n)
    exp = float(net.mean()) if n else None
    exp_ci = bootstrap_mean_ci(net) if n >= 2 else (None, None)
    r_mult = [t.net_pnl / t.risk_amount for t in trades if t.risk_amount]
    eq = [initial_capital]
    for x in net:
        eq.append(eq[-1] + x)
    # drawdown on the closed-trade equity curve (trade-by-trade, finer than daily)
    mdd, mdd_pct = max_drawdown(eq)
    daily_rets = []
    if daily_equity:
        prev = initial_capital
        for _, e in daily_equity:
            daily_rets.append((e - prev) / prev if prev else 0.0)
            prev = e
    sharpe, sortino = sharpe_sortino(daily_rets)

    def group(key):
        g = defaultdict(list)
        for t in trades:
            g[getattr(t, key) or "UNKNOWN"].append(t.net_pnl)
        return {k: {"trades": len(v), "net_pnl": round(sum(v), 2), "win_rate": round(sum(1 for x in v if x > 0) / len(v), 3)}
                for k, v in g.items()}

    sample_note = ("insufficient sample (<30 trades): metrics are not statistically meaningful" if n < 30 else
                   "small sample (<300 trades): wide confidence intervals" if n < 300 else "sample size adequate")
    out = {
        "trades": n, "wins": wins, "losses": losses,
        "win_rate": None if wr is None else round(wr, 4),
        "win_rate_ci95": [round(lo, 4), round(hi, 4)] if n else None,
        "gross_pnl": round(float(sum(t.gross_pnl for t in trades)), 2),
        "charges": round(float(sum(t.charges for t in trades)), 2),
        "net_pnl": round(float(net.sum()), 2) if n else 0.0,
        "avg_win": round(float(net[net > 0].mean()), 2) if wins else None,
        "avg_loss": round(float(net[net <= 0].mean()), 2) if losses else None,
        "expectancy": None if exp is None else round(exp, 2),
        "expectancy_ci95": [None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, 2) for v in exp_ci] if n else None,
        "expectancy_r": round(float(np.mean(r_mult)), 3) if r_mult else None,
        "profit_factor": None if pf is None else (round(pf, 3) if math.isfinite(pf) else "inf"),
        "max_drawdown": mdd, "max_drawdown_pct": mdd_pct,
        "sharpe": sharpe, "sortino": sortino,
        "avg_holding_minutes": round(float(np.mean([t.holding_minutes for t in trades])), 2) if n else None,
        "return_pct": round(float(net.sum()) / initial_capital * 100, 3) if n else 0.0,
        "by_exit_reason": dict(Counter(t.exit_reason for t in trades)),
        "by_regime": group("regime"), "by_side": group("side"), "by_symbol": group("symbol"),
        "sample_note": sample_note,
    }
    out["targets"] = {
        "win_rate_target": targets["win_rate"], "win_rate_met": bool(wr is not None and wr >= targets["win_rate"]),
        "win_rate_target_within_ci": bool(n and lo <= targets["win_rate"] <= hi),
        "profit_factor_target": targets["profit_factor"],
        "profit_factor_met": bool(pf is not None and pf > targets["profit_factor"]),
        "max_drawdown_target_pct": targets["max_drawdown_pct"], "max_drawdown_met": mdd_pct <= targets["max_drawdown_pct"],
        "positive_expectancy": bool(exp is not None and exp > 0),
        "positive_expectancy_significant": bool(n >= 2 and exp_ci[0] is not None and not math.isnan(exp_ci[0]) and exp_ci[0] > 0),
    }
    return out
