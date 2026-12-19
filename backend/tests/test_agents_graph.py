import time
import uuid
from datetime import timedelta

import numpy as np
import pytest

import app.agents.graph as graph_mod
from app.agents.context import NewsQueryResult, NewsRecord, StockMeta
from app.agents.frame_context import FrameContext
from app.agents.graph import build_trade_graph, evaluate
from app.agents.schemas import (
    AgentStatus,
    Decision,
    EvaluationRequest,
    FinalDecisionOutput,
    MarketAnalysisOutput,
    NewsIntelligenceOutput,
    RiskManagementOutput,
    Side,
    TechnicalAnalysisOutput,
    VolatilityLiquidityOutput,
)
from app.core.trading_config import TradingConfig
from app.market_data.base import DataSource, Quote
from app.risk.engine import AccountState
from app.strategies.registry import build_strategy


class Ctx(FrameContext):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.audits, self.executed, self.rejected, self.waited = [], [], [], []
        self.claimed = set()

    def claim_signal(self, key, attempt):
        if attempt > 1:
            return True
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True

    def audit(self, run_id, output, started, finished):
        self.audits.append(output)

    async def execute(self, state):
        self.executed.append(state)
        return {"status": "SUBMITTED"}

    async def on_rejected(self, state):
        self.rejected.append(state)

    async def on_wait(self, state):
        self.waited.append(state)


def make_ctx(synthetic, now, news_status="AVAILABLE", records=None, cfg=None):
    strat = build_strategy("VWAP_PULLBACK")
    cfg = cfg or TradingConfig()
    ctx = Ctx(cfg, strat, now=lambda: now, account=lambda: AccountState(100_000, 100_000),
              meta={s: StockMeta(s, "IT" if s == "INFY" else "Energy") for s in synthetic},
              quote=lambda s: Quote(s, now, 1000.0, 999.95, 1000.05, source=DataSource.SYNTHETIC),
              news=lambda s, t, h: NewsQueryResult(news_status, records or []))
    for s, df in synthetic.items():
        ctx.set_frame(s, strat.prepare(df))
    return ctx


def request(symbol, bar_ts, side=Side.LONG, decision_time=None, attempt=1, variant="D", mode="backtest"):
    return EvaluationRequest(run_id=str(uuid.uuid4()), signal_key=f"{symbol}|VWAP_PULLBACK|1|{bar_ts.isoformat()}|{side}",
                             attempt=attempt, symbol=symbol, side_hint=side, strategy_code="VWAP_PULLBACK",
                             strategy_version=1, bar_ts=bar_ts, bar_close_ts=bar_ts + timedelta(minutes=1),
                             decision_time=decision_time or bar_ts + timedelta(minutes=1, seconds=1), mode=mode,
                             data_source="synthetic", variant=variant)


def find_candidate(ctx, symbol):
    f = ctx.frames[symbol]
    mask = ctx.strategy.signal_mask(f)
    for i in np.flatnonzero(mask.to_numpy()):
        ev = ctx.strategy.evaluate_row(symbol, f, int(i))
        if ev.side:
            return f.index[i].to_pydatetime(), Side(ev.side)
    pytest.skip("no candidate in synthetic data")


# ---- fixed agent outputs used to drive specific paths -------------------------------------
def good_market(req, ctx):
    return MarketAnalysisOutput(market_trend="SIDEWAYS", market_regime="RANGE", trading_allowed=True,
                                market_confidence=0.6, index_source="index")


def good_tech(req, ctx):
    return TechnicalAnalysisOutput(stock_symbol=req.symbol, signal=req.side_hint, entry_price=1000.0,
                                   stop_loss=995.0 if req.side_hint == Side.LONG else 1005.0,
                                   target_price=1015.0 if req.side_hint == Side.LONG else 985.0,
                                   technical_confidence=1.0, trend_confirmation=True)


def good_news(req, ctx):
    return NewsIntelligenceOutput(stock_symbol=req.symbol, provider_status="AVAILABLE", trading_risk="LOW",
                                  recommendation="ALLOW")


def good_vol(req, ctx):
    return VolatilityLiquidityOutput(volatility_level="NORMAL", liquidity_score=1.0, spread_percentage=0.01,
                                     spread_source="quote", execution_risk="LOW", market_suitable=True,
                                     avg_volume_1m=100_000)


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(graph_mod, "analyze_market", good_market)
    monkeypatch.setattr(graph_mod, "analyze_technical", good_tech)
    monkeypatch.setattr(graph_mod, "analyze_news", good_news)
    monkeypatch.setattr(graph_mod, "analyze_volatility", good_vol)
    return monkeypatch


def _bar(synthetic):
    # 10:30 IST on the first synthetic day
    idx = synthetic["INFY"].index
    return idx[75].to_pydatetime()


async def test_happy_path_approves_and_executes(synthetic, patched):
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    g = build_trade_graph(ctx, inline=True)
    st = await evaluate(g, request("INFY", bar))
    assert st["decision"].decision == Decision.APPROVE, st["decision"].reasoning_summary
    assert st["risk"].approved and st["risk"].position_size > 0
    assert len(ctx.executed) == 1 and st["execution"]["status"] == "SUBMITTED"
    # parallel branch all ran, and every agent was audited
    assert {"technical", "news", "volatility"} <= set(st["trace"])
    assert {a.agent for a in ctx.audits} >= {"market", "technical", "news", "volatility", "risk", "decision"}


async def test_agent_exception_rejects(synthetic, patched):
    def boom(req, ctx):
        raise ValueError("bad data")

    patched.setattr(graph_mod, "analyze_volatility", boom)
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    st = await evaluate(build_trade_graph(ctx, inline=True), request("INFY", bar))
    assert st["volatility"].status == AgentStatus.FAILED
    assert st["decision"].decision == Decision.REJECT and "liquidity" in st["decision"].failed_checks
    assert ctx.executed == []


async def test_agent_timeout_rejects(synthetic, patched):
    def slow(req, ctx):
        time.sleep(0.5)
        return good_news(req, ctx)

    patched.setattr(graph_mod, "analyze_news", slow)
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    st = await evaluate(build_trade_graph(ctx, news_timeout=0.1, retries=1), request("INFY", bar))
    assert st["news"].status == AgentStatus.TIMEOUT and st["news"].attempts == 2
    assert st["decision"].decision == Decision.REJECT and ctx.executed == []


async def test_retry_then_success(synthetic, patched):
    calls = {"n": 0}

    def flaky(req, ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("transient")
        return good_news(req, ctx)

    patched.setattr(graph_mod, "analyze_news", flaky)
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    st = await evaluate(build_trade_graph(ctx, retries=2), request("INFY", bar))
    assert st["news"].ok and st["news"].attempts == 2
    assert st["decision"].decision == Decision.APPROVE


async def test_duplicate_signal_rejected(synthetic, patched):
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    g = build_trade_graph(ctx, inline=True)
    r1 = request("INFY", bar)
    await evaluate(g, r1)
    r2 = r1.model_copy(update={"run_id": str(uuid.uuid4())})
    st = await evaluate(g, r2)
    assert st["duplicate"] and st["decision"].decision == Decision.REJECT
    assert "not_duplicate" in st["decision"].failed_checks and len(ctx.executed) == 1


async def test_stale_data_waits_then_rejects(synthetic, patched):
    bar = _bar(synthetic)
    late = bar + timedelta(minutes=5)
    ctx = make_ctx(synthetic, late)
    g = build_trade_graph(ctx, inline=True)
    st = await evaluate(g, request("INFY", bar, decision_time=late))
    assert st["decision"].decision == Decision.WAIT and len(ctx.waited) == 1
    st = await evaluate(g, request("INFY", bar, decision_time=late, attempt=3))
    assert st["decision"].decision == Decision.REJECT


async def test_market_blocked_skips_parallel_agents(synthetic, patched):
    patched.setattr(graph_mod, "analyze_market", lambda r, c: MarketAnalysisOutput(
        market_regime="ABNORMAL", trading_allowed=False, rejection_reasons=["ABNORMAL_INDEX_MOVE"]))
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    st = await evaluate(build_trade_graph(ctx, inline=True), request("INFY", bar))
    assert st["technical"].status == AgentStatus.SKIPPED
    assert st["decision"].decision == Decision.REJECT and "market_suitable" in st["decision"].failed_checks


async def test_decision_failure_is_rejection(synthetic, patched):
    def broken(*a, **k):
        raise RuntimeError("bug")

    patched.setattr(graph_mod, "decide", broken)
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    st = await evaluate(build_trade_graph(ctx, inline=True), request("INFY", bar))
    assert st["decision"].decision == Decision.REJECT and ctx.executed == []


async def test_risk_rejection_overrides_confidence(synthetic, patched):
    ctx_acct = AccountState(100_000, 100_000, kill_switch=True)
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    ctx._account = lambda: ctx_acct
    st = await evaluate(build_trade_graph(ctx, inline=True), request("INFY", bar))
    assert st["decision"].confidence_score > 0.5
    assert st["decision"].decision == Decision.REJECT and "risk_approved" in st["decision"].failed_checks


async def test_variant_a_ignores_market_and_news(synthetic, patched):
    patched.setattr(graph_mod, "analyze_news", lambda r, c: NewsIntelligenceOutput(
        stock_symbol=r.symbol, provider_status="UNAVAILABLE", recommendation="REJECT"))
    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    g = build_trade_graph(ctx, inline=True)
    st_a = await evaluate(g, request("INFY", bar, variant="A"))
    assert st_a["decision"].decision == Decision.APPROVE
    st_d = await evaluate(g, request("INFY", bar + timedelta(minutes=1), variant="D",
                                     decision_time=bar + timedelta(minutes=2, seconds=1)))
    assert st_d["decision"].decision == Decision.REJECT and "news_risk" in st_d["decision"].failed_checks


# ---- real agents on synthetic data -------------------------------------------------------
async def test_real_agents_on_candidate(synthetic):
    ctx = make_ctx(synthetic, None)
    bar, side = find_candidate(ctx, "INFY")
    ctx._now = lambda: bar + timedelta(minutes=1, seconds=1)
    st = await evaluate(build_trade_graph(ctx, inline=True), request("INFY", bar, side=side))
    assert st["technical"].ok and st["technical"].signal == side
    assert st["market"].ok and st["market"].index_source == "index"
    assert st["decision"].decision in (Decision.APPROVE, Decision.REJECT)
    for c in st["decision"].checks:
        assert isinstance(c.passed, bool)


async def test_news_agent_policies(synthetic):
    from app.agents.news_agent import analyze_news

    ctx = make_ctx(synthetic, None)
    bar = _bar(synthetic)
    now = bar + timedelta(minutes=1)
    r = request("INFY", bar)
    ctx._news = lambda *a: NewsQueryResult("UNAVAILABLE", [])
    assert analyze_news(r, ctx).recommendation == "REJECT"
    ctx.config.agents.news_unavailable_policy = "allow_reduced_size"
    out = analyze_news(r, ctx)
    assert out.recommendation == "ALLOW_REDUCED" and out.size_factor == 0.5
    # a known high-impact event blocks even when the provider is down and policy allows
    ctx.config.agents.news_unavailable_policy = "allow"
    rec = NewsRecord(1, "INFY", "Infosys receives SEBI show-cause notice", "negative", 0.9, "lexicon",
                     "regulatory", 0.85, now - timedelta(minutes=10), now)
    ctx._news = lambda *a: NewsQueryResult("UNAVAILABLE", [rec])
    out = analyze_news(r, ctx)
    assert out.recommendation == "REJECT" and out.trading_risk == "HIGH"
    # future news is ignored (no look-ahead)
    fut = NewsRecord(2, "INFY", "Infosys fraud", "negative", 0.9, "lexicon", "litigation", 0.95,
                     now + timedelta(hours=1), now + timedelta(hours=1))
    ctx._news = lambda *a: NewsQueryResult("AVAILABLE", [fut])
    out = analyze_news(r, ctx)
    assert out.items == [] and out.recommendation == "ALLOW"
    # stale positive news for a long is low risk; old news is never "BREAKING"
    old = NewsRecord(3, "INFY", "Infosys wins large deal", "positive", 0.9, "lexicon", "order_win", 0.8,
                     now - timedelta(hours=30), now - timedelta(minutes=1))
    ctx._news = lambda *a: NewsQueryResult("AVAILABLE", [old])
    out = analyze_news(r, ctx)
    assert out.items[0].news_freshness == "STALE" and out.trading_risk == "LOW"


async def test_checkpoint_resume(synthetic, patched, tmp_path):
    from langgraph.checkpoint.memory import InMemorySaver

    class SimulatedCrash(BaseException):  # process dies mid-run (not a normal agent error)
        pass

    def blocking_news(req, ctx):
        raise SimulatedCrash()

    bar = _bar(synthetic)
    ctx = make_ctx(synthetic, bar + timedelta(minutes=1, seconds=1))
    saver = InMemorySaver()
    patched.setattr(graph_mod, "analyze_news", blocking_news)
    g = build_trade_graph(ctx, inline=True, checkpointer=saver)
    req = request("INFY", bar)
    with pytest.raises(SimulatedCrash):
        await evaluate(g, req)
    # "restart": rebuild graph with healthy agents and resume from checkpoint
    patched.setattr(graph_mod, "analyze_news", good_news)
    g2 = build_trade_graph(ctx, inline=True, checkpointer=saver)
    st = await graph_mod.resume(g2, req.run_id)
    assert st["decision"].decision == Decision.APPROVE
    assert st["trace"].count("market") == 1  # market was not re-run


def test_schema_validation_rejects_bad_output():
    with pytest.raises(Exception):
        RiskManagementOutput(approved="maybe")
    with pytest.raises(Exception):
        FinalDecisionOutput(decision="BUY")
    with pytest.raises(Exception):
        MarketAnalysisOutput(unknown_field=1)
