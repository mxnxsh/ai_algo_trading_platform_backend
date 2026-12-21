"""Event-driven backtester.

Uses exactly the production components: strategy, LangGraph agent workflow, risk engine,
ExecutionGateway and PaperBroker fill model. A SimulatedClock advances bar by bar.

Look-ahead protection
- Indicators and 5m trend are causal (unit-tested).
- A signal on bar t is decided at t+1m (bar close) and can only fill from bar t+1.
- Agents receive the bar timestamp and must not read rows after it (FrameContext.searchsorted).
- News: only articles published at or before the decision time.
"""
from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from app.agents.context import NewsQueryResult, StockMeta
from app.agents.frame_context import FrameContext
from app.agents.graph import build_trade_graph, evaluate
from app.agents.monitoring_agent import BarView, PositionView, monitor_position
from app.agents.schemas import Decision, EvaluationRequest, Side
from app.analytics.metrics import TradeRow, compute_metrics
from app.core.clock import IST, SimulatedClock, to_ist
from app.core.trading_config import TradingConfig
from app.execution.gateway import ExecutionGateway
from app.execution.interfaces import OrderPurpose, SimPosition
from app.execution.paper_broker import PaperBroker
from app.portfolio.tracker import DailyRiskTracker
from app.strategies.registry import build_strategy


class BacktestConfig(BaseModel):
    name: str = "backtest"
    strategy_code: str = "VWAP_PULLBACK"
    strategy_type: str | None = None          # defaults to strategy_code for built-in strategies
    strategy_params: dict | None = None
    strategy_version: int = 1
    symbols: list[str]
    start: date | None = None
    end: date | None = None
    trade_start: date | None = None          # bars before this are warm-up only
    initial_capital: float = Field(100_000, gt=0)
    variant: str = Field("D", pattern="^[ABCD]$")
    trading_config: TradingConfig = TradingConfig()
    news_mode: str = Field("none", pattern="^(none|db)$")
    news_unavailable_policy: str = Field("allow", pattern="^(reject|allow_reduced_size|allow)$")
    index_symbol: str = "NIFTY50"
    data_source: str = "csv"
    compute_counterfactuals: bool = True


@dataclass
class BacktestResult:
    config: dict
    trades: list[dict]
    metrics: dict
    equity_curve: list[dict]
    agent_stats: dict
    notes: list[str] = field(default_factory=list)


def signal_key(symbol: str, code: str, version: int, bar_ts: datetime, side: str) -> str:
    return f"{symbol}|{code}|v{version}|{pd.Timestamp(bar_ts).isoformat()}|{side}"


def counterfactual_r(feats: pd.DataFrame, i: int, side: str, stop: float, target: float, max_bars: int) -> float | None:
    """POST-HOC analytics only: R outcome of a simple bracket from next bar open (no costs)."""
    if i + 1 >= len(feats):
        return None
    entry = float(feats["open"].iloc[i + 1])
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    day = feats.index[i].tz_convert(IST).date()
    last = entry
    for j in range(i + 1, min(len(feats), i + 1 + max_bars)):
        if feats.index[j].tz_convert(IST).date() != day:
            break
        h, low = float(feats["high"].iloc[j]), float(feats["low"].iloc[j])
        if side == "LONG":
            if low <= stop:
                return -1.0
            if h > target:
                return (target - entry) / risk
        else:
            if h >= stop:
                return -1.0
            if low < target:
                return (entry - target) / risk
        last = float(feats["close"].iloc[j])
    sign = 1 if side == "LONG" else -1
    return (last - entry) * sign / risk


class _BacktestContext(FrameContext):
    def __init__(self, *a, gateway_factory=None, **k):
        super().__init__(*a, **k)
        self.claimed: set[str] = set()
        self.agent_status: Counter = Counter()
        self.failed_checks: Counter = Counter()
        self.decisions: Counter = Counter()
        self.waits: dict[str, tuple[EvaluationRequest, int]] = {}
        self.decision_log: list[dict] = []
        self.gateway: ExecutionGateway | None = None

    def claim_signal(self, key, attempt):
        if attempt > 1:
            return key in self.waits
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True

    def audit(self, run_id, output, started, finished):
        self.agent_status[f"{output.agent}:{output.status}"] += 1

    async def execute(self, state):
        return self.gateway.execute(state)

    async def on_rejected(self, state):
        self.waits.pop(state["request"].signal_key, None)

    async def on_wait(self, state):
        r = state["request"]
        self.waits[r.signal_key] = (r, r.attempt)


async def run_backtest(cfg: BacktestConfig, frames: dict[str, pd.DataFrame], news_query=None) -> BacktestResult:
    notes: list[str] = []
    tc = cfg.trading_config.model_copy(deep=True)
    tc.agents.news_unavailable_policy = cfg.news_unavailable_policy
    tc.risk.virtual_capital = cfg.initial_capital
    strat = build_strategy(cfg.strategy_type or cfg.strategy_code, cfg.strategy_params, cfg.strategy_version,
                           code=cfg.strategy_code)
    syms = [s for s in cfg.symbols if s in frames and s != cfg.index_symbol and not frames[s].empty]
    if not syms:
        raise ValueError("no data for requested symbols")
    missing = sorted(set(cfg.symbols) - set(syms) - {cfg.index_symbol})
    if missing:
        notes.append(f"no data for: {', '.join(missing)}")

    def cut(df):
        if cfg.start is None and cfg.end is None:
            return df
        d = df.index.tz_convert(IST).date
        m = np.ones(len(df), dtype=bool)
        if cfg.start:
            m &= d >= cfg.start
        if cfg.end:
            m &= d <= cfg.end
        return df[m]

    data = {s: cut(frames[s]) for s in syms}
    first_ts = min(df.index[0] for df in data.values() if not df.empty)
    clock = SimulatedClock(first_ts.to_pydatetime())
    meta = {s: StockMeta(s) for s in syms}
    events: list[tuple[str, object]] = []
    broker = PaperBroker(cfg.initial_capital, tc.execution, clock, listener=lambda e, o: events.append((e, o)),
                         tick_size=lambda s: meta.get(s, StockMeta(s)).tick_size)
    tracker = DailyRiskTracker(broker)

    def news_fn(symbol, as_of, hours):
        if cfg.news_mode == "db" and news_query is not None:
            return news_query(symbol, as_of, hours)
        return NewsQueryResult("UNAVAILABLE", [], "backtest news_mode=none")

    ctx = _BacktestContext(tc, strat, now=clock.now, account=tracker.account_state, meta=meta, news=news_fn,
                           index_symbol=cfg.index_symbol)
    ctx.gateway = ExecutionGateway(broker, lambda: tc, tracker.account_state, ctx.stock_meta)
    feats: dict[str, pd.DataFrame] = {}
    masks: dict[str, np.ndarray] = {}
    for s in syms:
        f = strat.prepare(data[s])
        ctx.set_frame(s, f)
        feats[s] = ctx.frames[s]
        masks[s] = strat.signal_mask(feats[s], allow_short=tc.risk.allow_short).to_numpy()
    if cfg.index_symbol in frames and not frames[cfg.index_symbol].empty:
        ctx.set_frame(cfg.index_symbol, strat.prepare(cut(frames[cfg.index_symbol])))
    else:
        notes.append("no NIFTY50 data: market agent used the watchlist universe as a proxy")
    if cfg.news_mode == "none" and cfg.variant in ("C", "D"):
        notes.append(f"news data not available in backtest; news filter applied policy '{cfg.news_unavailable_policy}'")

    graph = build_trade_graph(ctx, inline=True, disabled_agents=set(tc.agents.disabled_agents))
    sq_off = tc.session.square_off_at
    timeline = sorted(set().union(*[set(f.index) for f in feats.values()]))
    pos_of = {s: {ts: i for i, ts in enumerate(feats[s].index)} for s in syms}
    arr = {s: feats[s][["open", "high", "low", "close", "volume", "atr"]].to_numpy(dtype=float) for s in syms}
    trades: list[dict] = []
    trade_rows: list[TradeRow] = []
    daily_equity: list[tuple[date, float]] = []
    equity_curve: list[dict] = []
    current_day: date | None = None
    trade_by_key: dict[str, float] = {}
    candidates: list[dict] = []

    def drain_events():
        while events:
            e, o = events.pop(0)
            if e == "order_submitted" and o.purpose == OrderPurpose.ENTRY:
                tracker.on_entry(o.signal_key)
            if e == "position_closed":
                p: SimPosition = o
                tracker.on_trade_closed(p.realized_pnl, p.charges)
                hold = (p.closed_at - p.opened_at).total_seconds() / 60
                row = TradeRow(p.symbol, p.side, p.opened_at, p.closed_at, p.quantity, p.avg_entry_price,
                               p.avg_exit_price, round(p.realized_pnl, 2), round(p.charges, 2), p.net_pnl,
                               p.exit_reason, round(hold, 2), p.meta.get("risk_amount"), p.meta.get("market_regime"),
                               cfg.strategy_code, to_ist(p.opened_at).date())
                trade_rows.append(row)
                trade_by_key[p.signal_key] = p.net_pnl
                trades.append({**row.__dict__, "entry_at": p.opened_at.isoformat(), "exit_at": p.closed_at.isoformat(),
                               "day": str(row.day), "signal_key": p.signal_key,
                               "planned_rr": p.meta.get("planned_rr"), "features": p.meta.get("features")})

    def end_of_day(last_ts):
        for p in broker.open_positions():
            last = broker.last_price.get(p.symbol, p.avg_entry_price)
            broker.force_close(p.position_id, last, last_ts, "FORCED_EOD_CLOSE")
        for o in broker.active_orders():
            broker.cancel_order(o.client_order_id, "EOD")
        drain_events()
        daily_equity.append((current_day, broker.equity()))

    last_ts = None
    for ts in timeline:
        d = ts.tz_convert(IST).date()
        if current_day is not None and d != current_day:
            end_of_day(last_ts)
        if d != current_day:
            current_day = d
            tracker.roll(d)
            ctx.waits.clear()
        bar_close = (ts + pd.Timedelta(minutes=1)).to_pydatetime()
        clock.set(bar_close)
        active = [s for s in syms if ts in pos_of[s]]
        ts_py = ts.to_pydatetime()
        for s in active:
            o_, h_, l_, c_, v_, _ = arr[s][pos_of[s][ts]]
            broker.on_bar(s, ts_py, o_, h_, l_, c_, v_)
        drain_events()
        tracker.mark_equity()
        last_ts = bar_close

        # --- monitoring of open positions
        for p in list(broker.open_positions()):
            if p.symbol not in active:
                continue
            i = pos_of[p.symbol][ts]
            f = feats[p.symbol]
            o_, h_, l_, c_, _, a_ = arr[p.symbol][i]
            opp = False
            if masks[p.symbol][i]:
                ev = strat.evaluate_row(p.symbol, f, i)
                opp = ev.side is not None and ev.side != p.side
            mon = monitor_position(
                PositionView(p.position_id, p.symbol, p.side, p.open_quantity, p.avg_entry_price, p.initial_stop,
                             p.stop_loss, p.target_price, p.opened_at, p.max_favorable_price),
                BarView(bar_close, o_, h_, l_, c_, None if np.isnan(a_) else a_, opp),
                bar_close, tc, strat.params.model_dump())
            if mon.action == "EXIT":
                broker.exit_position(p.position_id, mon.reason)
            elif mon.action == "MODIFY_STOP" and mon.new_stop is not None:
                broker.modify_stop(p.position_id, mon.new_stop)
        drain_events()

        if cfg.trade_start and d < cfg.trade_start:
            continue
        if to_ist(bar_close).time() >= sq_off:
            continue
        # --- WAIT re-evaluations on the new bar
        reqs: list[EvaluationRequest] = []
        for key, (old, att) in list(ctx.waits.items()):
            if old.symbol in active:
                reqs.append(old.model_copy(update={"run_id": str(uuid.uuid4()), "attempt": att + 1, "bar_ts": ts.to_pydatetime(),
                                                   "bar_close_ts": bar_close, "decision_time": bar_close + timedelta(seconds=1)}))
        # --- new signals
        for s in active:
            i = pos_of[s][ts]
            if not masks[s][i]:
                continue
            ev = strat.evaluate_row(s, feats[s], i, meta[s].tick_size, tc.risk.allow_short)
            if not ev.side:
                continue
            key = signal_key(s, cfg.strategy_code, cfg.strategy_version, ts, ev.side)
            cand = {"signal_key": key, "symbol": s, "side": ev.side, "bar_ts": ts.isoformat(), "i": i,
                    "stop": ev.stop, "target": ev.target}
            candidates.append(cand)
            reqs.append(EvaluationRequest(run_id=str(uuid.uuid4()), signal_key=key, symbol=s, side_hint=Side(ev.side),
                                          strategy_code=cfg.strategy_code, strategy_version=cfg.strategy_version,
                                          bar_ts=ts.to_pydatetime(), bar_close_ts=bar_close,
                                          decision_time=bar_close + timedelta(seconds=1), mode="backtest",
                                          data_source=cfg.data_source, variant=cfg.variant))
        for req in reqs:
            st = await evaluate(graph, req)
            dec = st["decision"]
            ctx.decisions[str(dec.decision)] += 1
            for c in dec.failed_checks:
                ctx.failed_checks[c] += 1
            ctx.decision_log.append({"signal_key": req.signal_key, "decision": str(dec.decision),
                                     "failed": dec.failed_checks, "regime": st["market"].market_regime,
                                     "execution": st.get("execution")})
            if req.attempt > 1 and dec.decision != Decision.WAIT:
                ctx.waits.pop(req.signal_key, None)
        drain_events()
        if bar_close.minute % 15 == 0:
            equity_curve.append({"ts": bar_close.isoformat(), "equity": broker.equity()})
    if current_day is not None:
        end_of_day(last_ts)
    equity_curve.append({"ts": last_ts.isoformat() if last_ts else None, "equity": broker.equity()})

    metrics = compute_metrics(trade_rows, cfg.initial_capital, daily_equity)
    metrics["reconciliation_issues"] = broker.reconcile()
    metrics["final_equity"] = broker.equity()
    metrics["days"] = len(daily_equity)

    # --- agent analytics
    approved_keys = {x["signal_key"] for x in ctx.decision_log if x["decision"] == "APPROVE"}
    rejected = [c for c in candidates if c["signal_key"] not in approved_keys]
    cf = []
    if cfg.compute_counterfactuals:
        for c in rejected:
            r = counterfactual_r(feats[c["symbol"]], c["i"], c["side"], c["stop"], c["target"],
                                 tc.session.max_holding_minutes)
            if r is not None:
                cf.append(r)
    exec_wins = sum(1 for k in approved_keys if trade_by_key.get(k, 0) > 0)
    exec_n = sum(1 for k in approved_keys if k in trade_by_key)
    agent_stats = {
        "candidates": len(candidates), "decisions": dict(ctx.decisions), "failed_checks": dict(ctx.failed_checks),
        "agent_status": dict(ctx.agent_status),
        "approved_traded": exec_n, "approved_win_rate": round(exec_wins / exec_n, 4) if exec_n else None,
        "rejected_counterfactual": {
            "n": len(cf), "mean_r_gross": round(float(np.mean(cf)), 3) if cf else None,
            "would_have_won_pct": round(float(np.mean([x > 0 for x in cf])) * 100, 1) if cf else None,
            "note": "post-hoc, gross of costs, simple bracket; for false-negative analysis only",
        },
        "regime_counts": dict(Counter(x["regime"] for x in ctx.decision_log)),
    }
    return BacktestResult(cfg.model_dump(mode="json"), trades, metrics, equity_curve, agent_stats, notes)


def split_days(days: list[date], fractions=(0.6, 0.2, 0.2)) -> dict[str, list[date]]:
    """Chronological development / validation / out-of-sample split."""
    days = sorted(days)
    n = len(days)
    a = int(round(n * fractions[0]))
    b = a + int(round(n * fractions[1]))
    return {"development": days[:a], "validation": days[a:b], "out_of_sample": days[b:]}


def trading_days_in(frames: dict[str, pd.DataFrame]) -> list[date]:
    s: set[date] = set()
    for f in frames.values():
        s.update(f.index.tz_convert(IST).date)
    return sorted(s)


async def run_split_backtests(cfg: BacktestConfig, frames: dict[str, pd.DataFrame], news_query=None) -> dict:
    days = trading_days_in({k: v for k, v in frames.items() if k in cfg.symbols})
    parts = split_days(days)
    out = {}
    for name, ds in parts.items():
        if not ds:
            out[name] = {"error": "no days"}
            continue
        warm = days[max(0, days.index(ds[0]) - 1)]
        c = cfg.model_copy(update={"start": warm, "end": ds[-1], "trade_start": ds[0], "name": f"{cfg.name}:{name}"})
        r = await run_backtest(c, frames, news_query)
        out[name] = {"days": [str(ds[0]), str(ds[-1]), len(ds)], "metrics": r.metrics, "agent_stats": r.agent_stats,
                     "notes": r.notes}
    return out


async def run_comparative(cfg: BacktestConfig, frames: dict[str, pd.DataFrame], news_query=None) -> dict:
    """Variants A (technical+risk), B (+market), C (+market+news), D (all agents) on identical data."""
    res = {}
    for v in "ABCD":
        r = await run_backtest(cfg.model_copy(update={"variant": v, "name": f"{cfg.name}:{v}"}), frames, news_query)
        res[v] = r
    return res


async def run_walk_forward(cfg: BacktestConfig, frames: dict[str, pd.DataFrame], train_days: int, test_days: int,
                           param_grid: list[dict] | None = None, news_query=None) -> dict:
    """Rolling walk-forward. If a param grid is given, params are chosen on each TRAIN window by net
    expectancy and evaluated on the following TEST window only. Reported results are test-only."""
    days = trading_days_in({k: v for k, v in frames.items() if k in cfg.symbols})
    grid = param_grid or [cfg.strategy_params or {}]
    windows, oos_trades = [], []
    start = 0
    while start + train_days + test_days <= len(days):
        tr = days[start:start + train_days]
        te = days[start + train_days:start + train_days + test_days]
        best, best_score = grid[0], -np.inf
        if len(grid) > 1:
            for g in grid:
                c = cfg.model_copy(update={"strategy_params": {**(cfg.strategy_params or {}), **g}, "start": tr[0],
                                           "end": tr[-1], "trade_start": tr[min(1, len(tr) - 1)]})
                m = (await run_backtest(c, frames, news_query)).metrics
                score = m["expectancy"] if m["expectancy"] is not None and m["trades"] >= 5 else -np.inf
                if score > best_score:
                    best, best_score = g, score
        c = cfg.model_copy(update={"strategy_params": {**(cfg.strategy_params or {}), **best},
                                   "start": tr[-1], "end": te[-1], "trade_start": te[0]})
        r = await run_backtest(c, frames, news_query)
        oos_trades.extend(r.trades)
        windows.append({"train": [str(tr[0]), str(tr[-1])], "test": [str(te[0]), str(te[-1])], "params": best,
                        "train_score": None if best_score == -np.inf else round(float(best_score), 2),
                        "test_metrics": {k: r.metrics[k] for k in ("trades", "win_rate", "net_pnl", "expectancy",
                                                                   "profit_factor", "max_drawdown_pct")}})
        start += test_days
    rows = [TradeRow(t["symbol"], t["side"], t["entry_at"], t["exit_at"], t["quantity"], t["entry_price"],
                     t["exit_price"], t["gross_pnl"], t["charges"], t["net_pnl"], t["exit_reason"],
                     t["holding_minutes"], t.get("risk_amount"), t.get("regime")) for t in oos_trades]
    return {"windows": windows, "out_of_sample_metrics": compute_metrics(rows, cfg.initial_capital),
            "note": "metrics are from test windows only"}


def group_regime_performance(trades: list[dict]) -> dict:
    g = defaultdict(list)
    for t in trades:
        g[t.get("regime") or "UNKNOWN"].append(t["net_pnl"])
    return {k: {"n": len(v), "net": round(sum(v), 2)} for k, v in g.items()}
