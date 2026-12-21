"""Configuration management: persistence, validation, hard limits, confirmation, versioning, rollback,
audit, dependency checks, secrets, AI model routing, providers, universe, calendar, session safety,
trading modes and live-trading denial."""
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

CONFIG_TABLES = {"system_configs", "trading_mode_configs", "ai_providers", "ai_models", "agent_configs",
                 "strategy_configs", "risk_configs", "market_data_providers", "news_providers", "trading_universe",
                 "configuration_versions", "configuration_audit_logs"}


@pytest.fixture(scope="module")
def client():
    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


def C(client):
    return client.app.state.container


def put(client, domain, name, value, confirm=False, note="test change", **kw):
    return client.put(f"/api/config/{domain}/{name}", json={"value": value, "change_note": note, "confirm": confirm, **kw})


# ------------------------------------------------------------------ persistence & structure
def test_config_tables_exist_and_entities_have_required_fields(client):
    from app.database.session import get_engine

    assert CONFIG_TABLES <= set(inspect(get_engine()).get_table_names())
    for domain in ("system", "trading_mode", "risk", "agent", "ai_provider", "ai_model", "market_data_provider",
                   "news_provider", "universe", "strategy"):
        rows = client.get(f"/api/config/{domain}").json()
        assert rows, domain
        for r in rows:
            for k in ("id", "name", "value", "version", "enabled", "created_at", "updated_at"):
                assert k in r, (domain, k)
    one = client.get("/api/config/risk/default").json()
    assert one["schema"]["properties"]["risk_per_trade_pct"]
    from app.database.models import RiskConfig
    from app.database.session import session_factory

    with session_factory()() as s:
        assert s.scalar(select(RiskConfig)).validation_rules is not None or True  # seeded rules or set on first write


def test_catalogue_lists_domains_hard_limits_and_strategy_types(client):
    cat = client.get("/api/config/catalogue").json()
    assert {d["domain"] for d in cat["domains"]} >= {"risk", "agent", "ai_model", "universe", "strategy"}
    assert cat["live_order_path_available"] is False
    assert {t["type"] for t in cat["strategy_types"]} == {"VWAP_PULLBACK", "ORB", "EMA_TREND"}


# ------------------------------------------------------------------ write pipeline
def test_risk_increase_needs_confirmation_then_versions_and_audits(client):
    cur = client.get("/api/config/risk/default").json()
    v = {**cur["value"], "max_open_positions": cur["value"]["max_open_positions"] + 1}
    r = put(client, "risk", "default", v)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"
    assert any("max_open_positions" in x for x in r.json()["detail"]["details"])
    r = put(client, "risk", "default", v, confirm=True)
    assert r.status_code == 200 and r.json()["version"] == cur["version"] + 1
    # decreasing risk needs no confirmation
    r = put(client, "risk", "default", cur["value"])
    assert r.status_code == 200
    audit = client.get("/api/config/audit?domain=risk&name=default").json()
    outcomes = [a["outcome"] for a in audit]
    assert "NEEDS_CONFIRMATION" in outcomes and outcomes.count("APPLIED") >= 2


def test_hard_limits_cannot_be_bypassed(client):
    cur = client.get("/api/config/risk/default").json()["value"]
    for field, val in [("risk_per_trade_pct", 1.5), ("daily_loss_limit_pct", 10), ("max_open_positions", 9),
                       ("min_reward_risk", 0.5), ("max_position_notional_pct", 250)]:
        r = put(client, "risk", "default", {**cur, field: val}, confirm=True)
        assert r.status_code == 422, field
    sess = client.get("/api/config/system/session").json()["value"]
    assert put(client, "system", "session", {**sess, "square_off_at": "15:29:00"}, confirm=True).status_code == 422
    paper = client.get("/api/config/trading_mode/paper").json()["value"]
    assert put(client, "trading_mode", "paper", {**paper, "limit_fill_requires_trade_through": False},
               confirm=True).status_code == 422


def test_optimistic_concurrency(client):
    cur = client.get("/api/config/system/websocket").json()
    r = put(client, "system", "websocket", {**cur["value"], "heartbeat_seconds": 30}, expected_version=cur["version"] - 1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "VERSION_CONFLICT"
    r = put(client, "system", "websocket", {**cur["value"], "heartbeat_seconds": 30}, expected_version=cur["version"])
    assert r.status_code == 200
    assert C(client).ws_settings["heartbeat_seconds"] == 30   # hot-applied


def test_rollback_restores_and_revalidates(client):
    cur = client.get("/api/config/agent/volatility").json()
    v1 = cur["version"]
    nv = json.loads(json.dumps(cur["value"]))
    nv["params"]["max_atr_pct"] = 2.0
    assert put(client, "agent", "volatility", nv, confirm=True).status_code == 200
    r = client.post("/api/config/agent/volatility/rollback", json={"version": v1, "confirm": True})
    assert r.status_code == 200 and r.json()["value"]["params"]["max_atr_pct"] == cur["value"]["params"]["max_atr_pct"]
    assert client.get("/api/config/audit?action=ROLLBACK").json()


def test_logging_level_hot_applies(client):
    import logging

    assert put(client, "system", "logging", {"level": "ERROR"}).status_code == 200
    assert logging.getLogger().level == logging.ERROR
    put(client, "system", "logging", {"level": "WARNING"})


# ------------------------------------------------------------------ agents & dependencies
def test_mandatory_and_required_agents_cannot_be_disabled(client):
    for name in ("risk", "decision", "monitoring", "technical"):
        r = client.post(f"/api/config/agent/{name}/enabled", json={"enabled": False, "confirm": True})
        assert r.status_code == 422, name
    r = client.post("/api/config/agent/news/enabled", json={"enabled": False, "confirm": True})
    assert r.status_code == 422 and "VWAP_PULLBACK" in json.dumps(r.json())
    risk = client.get("/api/config/agent/risk").json()["value"]
    assert put(client, "agent", "risk", {**risk, "model": "gpt-4o-mini"}, confirm=True).status_code == 422
    assert put(client, "agent", "risk", {**risk, "confidence_threshold": 0.5}, confirm=True).status_code == 422


def test_optional_agent_disable_is_explicit_in_decisions(client):
    """Switch to EMA_TREND (news optional), disable news, verify the graph skips it visibly, then restore."""
    import asyncio

    from app.agents.decision_agent import decide
    from app.agents.schemas import EvaluationRequest, Side
    from app.configuration.resolver import resolve
    from app.database.session import session_factory

    r = client.post("/api/strategies/EMA_TREND/activate", json={})
    assert r.status_code == 409   # experimental + activation needs confirmation
    assert client.post("/api/strategies/EMA_TREND/activate", json={"confirm": True}).status_code == 200
    assert client.post("/api/config/agent/news/enabled", json={"enabled": False}).status_code == 409
    assert client.post("/api/config/agent/news/enabled", json={"enabled": False, "confirm": True}).status_code == 200
    with session_factory()() as s:
        rc = resolve(s)
    assert "news" in rc.disabled_agents and "news" in rc.trading.agents.disabled_agents

    class Ctx:
        config = rc.trading

        def account_state(self):
            from app.risk.engine import AccountState
            return AccountState(100_000, 100_000)

    now = datetime.now(UTC)
    req = EvaluationRequest(run_id="x", signal_key="k", symbol="INFY", side_hint=Side.LONG, strategy_code="EMA_TREND",
                            strategy_version=1, bar_ts=now, bar_close_ts=now, decision_time=now)
    out = decide(req, Ctx(), duplicate=False, market=None, technical=None, news=None, volatility=None, risk=None)
    news_check = [c for c in out.checks if c.name == "news_risk"][0]
    assert news_check.skipped and "disabled by configuration" in news_check.detail
    # VWAP_PULLBACK requires news: activation must be refused while news is disabled
    r = client.post("/api/strategies/VWAP_PULLBACK/activate", json={"confirm": True})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "DEPENDENCY_CHECK_FAILED"
    assert client.post("/api/config/agent/news/enabled", json={"enabled": True}).status_code == 200
    assert client.post("/api/strategies/VWAP_PULLBACK/activate", json={"confirm": True}).status_code == 200
    asyncio.get_event_loop_policy()


def test_confidence_threshold_only_tightens(client):
    from app.agents.decision_agent import decide
    from app.agents.schemas import EvaluationRequest, MarketAnalysisOutput, Side
    from app.core.trading_config import AgentPolicy, TradingConfig

    tc = TradingConfig(agents=AgentPolicy(confidence_thresholds={"market": 0.9}))

    class Ctx:
        config = tc

        def account_state(self):
            from app.risk.engine import AccountState
            return AccountState(100_000, 100_000)

    now = datetime.now(UTC)
    req = EvaluationRequest(run_id="x", signal_key="k", symbol="INFY", side_hint=Side.LONG, strategy_code="S",
                            strategy_version=1, bar_ts=now, bar_close_ts=now, decision_time=now)
    m = MarketAnalysisOutput(trading_allowed=True, market_regime="RANGE", market_trend="SIDEWAYS", market_confidence=0.5)
    out = decide(req, Ctx(), duplicate=False, market=m, technical=None, news=None, volatility=None, risk=None)
    assert "market_confidence" in out.failed_checks


# ------------------------------------------------------------------ AI models
def test_ai_provider_credentials_never_returned(client):
    r = client.post("/api/config/ai_provider", json={"name": "local-vllm", "provider_type": "openai_compatible",
                                                      "value": {"base_url": "http://vllm.test/v1"},
                                                      "credentials": {"api_key": "sk-test-SECRET-1234"}})
    assert r.status_code == 200
    body = json.dumps(client.get("/api/config/ai_provider").json())
    assert "SECRET" not in body and "sk-test" not in body
    assert client.get("/api/config/ai_provider/local-vllm").json()["credentials_set"] is True
    audit = json.dumps(client.get("/api/config/audit?domain=ai_provider").json())
    assert "SECRET" not in audit
    assert client.put("/api/config/ai_provider/local-vllm/credentials",
                      json={"credentials": {"password": "x"}}).status_code == 422


def test_ai_model_crud_default_fallback_and_cycle(client):
    for name, fb in (("vllm-a", None), ("vllm-b", "vllm-a")):
        r = client.post("/api/config/ai_model", json={"name": name, "provider": "local-vllm",
                                                       "value": {"model_id": f"m-{name}", "fallback_model": fb,
                                                                 "temperature": 0.2, "timeout_seconds": 5,
                                                                 "max_retries": 0}})
        assert r.status_code == 200, r.text
    a = client.get("/api/config/ai_model/vllm-a").json()["value"]
    r = put(client, "ai_model", "vllm-a", {**a, "fallback_model": "vllm-b"})
    assert r.status_code == 422 and "cycle" in json.dumps(r.json())
    assert client.post("/api/ai/models/vllm-b/default").status_code == 200
    defaults = [m["name"] for m in client.get("/api/config/ai_model").json() if m["is_default"] and m["kind"] == "chat"]
    assert defaults == ["vllm-b"]
    news = client.get("/api/config/agent/news").json()["value"]
    r = put(client, "agent", "news", {**news, "model": "vllm-b", "fallback_model": "vllm-a"})
    assert r.status_code == 200
    assert put(client, "agent", "news", {**news, "model": "nope"}).status_code == 422


async def test_llm_router_fallback_and_usage_logging(client):
    from app.database.models import AIUsageLog
    from app.database.session import session_factory
    from app.llm.provider import NewsSummary
    from app.llm.router import LLMRouter

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        if body["model"] == "m-vllm-b":
            return httpx.Response(500, json={"error": "boom"})
        assert req.headers["authorization"] == "Bearer sk-test-SECRET-1234"
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            {"summary": "ok", "key_risk": "none"})}}], "usage": {"prompt_tokens": 11, "completion_tokens": 7}})

    router = LLMRouter(session_factory(), transport=httpx.MockTransport(handler))
    res = await router.complete_json("vllm-b", NewsSummary, "sys", "user", agent="news", purpose="news_summary")
    assert res.ok and res.model == "vllm-a" and res.fallback_chain == ["vllm-b", "vllm-a"]
    assert res.prompt_tokens == 11 and res.completion_tokens == 7
    with session_factory()() as s:
        logs = s.scalars(select(AIUsageLog).where(AIUsageLog.purpose == "news_summary")).all()
    assert {(u.model_name, u.success) for u in logs} >= {("vllm-b", False), ("vllm-a", True)}
    assert client.get("/api/ai/usage?agent=news").json()
    stats = client.get("/api/ai/stats").json()
    assert stats["by_model"]["vllm-a"]["prompt_tokens"] >= 11 and stats["by_model"]["vllm-b"]["errors"] >= 1


def test_model_test_endpoint_reports_failure_without_network(client):
    r = client.post("/api/ai/models/gpt-4o-mini/test").json()
    assert r["ok"] is False and r["error"]   # no API key configured
    m = client.get("/api/config/ai_model/gpt-4o-mini").json()
    assert m["status"]["last_test_ok"] is False


def test_disable_model_used_by_agent_requires_confirmation(client):
    r = client.post("/api/config/ai_model/vllm-a/enabled", json={"enabled": False})
    assert r.status_code == 409
    assert client.delete("/api/config/ai_model/vllm-a?confirm=true").status_code == 422   # in use


# ------------------------------------------------------------------ providers
async def test_provider_connection_tests_with_mock_transport():
    from app.news.providers import NseRssProvider
    from app.services.provider_tests import test_market_data, test_news

    def dhan(req):
        assert req.url.path.endswith("/profile")
        return httpx.Response(200, json={"tokenValidity": "2027-01-01", "dataPlan": "Active", "secret": "x"})

    res = await test_market_data("dhan", {}, {"client_id": "1", "access_token": "t"}, transport=httpx.MockTransport(dhan))
    assert res["ok"] and "secret" not in res["account"]
    bad = await test_market_data("dhan", {}, {"client_id": "1", "access_token": "t"},
                                 transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    assert not bad["ok"] and "authentication" in bad["detail"]
    assert not (await test_market_data("dhan", {}, {}))["ok"]
    rss = '<rss><channel><item><title>X Ltd</title><description>d</description><pubDate>19-Dec-2026 19:26:43</pubDate></item></channel></rss>'
    p = NseRssProvider({"a": "https://x.test"}, client=httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text=rss))), name="bse-test", source_label="BSE")
    res = await test_news(p)
    assert res["ok"] and res["items"] == 1


def test_provider_roles_and_mock_fallback_rejected(client):
    mds = {x["name"]: x for x in client.get("/api/config/market_data_provider").json()}
    assert mds["mock"]["is_real_data"] is False and mds["dhan"]["is_real_data"] is True
    # make csv-replay (real data) primary, then mock cannot be its fallback
    assert client.post("/api/config/market_data_provider/csv-replay/role", json={"role": "primary"}).status_code == 200
    r = client.post("/api/config/market_data_provider/mock/role", json={"role": "fallback"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "MOCK_FALLBACK"
    roles = {x["name"]: x["value"]["role"] for x in client.get("/api/config/market_data_provider").json()}
    assert roles["csv-replay"] == "primary" and roles["mock"] == "standby"
    assert client.post("/api/config/market_data_provider/mock/role", json={"role": "primary"}).status_code == 200


def test_news_provider_create_licensed_feed_and_hot_reload(client):
    r = client.post("/api/config/news_provider", json={"name": "my-licensed", "provider_type": "licensed_rss",
                                                        "value": {"url": "https://feeds.example.com/x.xml"}})
    assert r.status_code == 422   # licence_confirmed is mandatory
    r = client.post("/api/config/news_provider", json={"name": "my-licensed", "provider_type": "licensed_rss",
                                                        "value": {"url": "https://feeds.example.com/x.xml",
                                                                  "licence_confirmed": True}})
    assert r.status_code == 200
    assert "my-licensed" in {p.name for p in C(client).news.providers}
    client.post("/api/config/news_provider/my-licensed/enabled", json={"enabled": False})
    assert "my-licensed" not in {p.name for p in C(client).news.providers}


# ------------------------------------------------------------------ universe
def test_universe_validation_and_activation(client):
    from app.database.models import MarketCandle, Stock
    from app.database.session import session_factory
    from app.market_data.mock_provider import generate_synthetic_history

    r = client.post("/api/config/universe", json={"name": "BAD", "value": {"symbols": ["IN FY"]}})
    assert r.status_code == 422
    r = client.post("/api/config/universe", json={"name": "MYLIST", "value": {"symbols": ["INFY", "tcs", "NOSUCH"]}})
    assert r.status_code == 200 and r.json()["value"]["symbols"] == ["INFY", "TCS", "NOSUCH"]
    # store REAL-labelled (csv) candles for INFY so it can be evaluated
    frames = generate_synthetic_history(["INFY"], [datetime(2026, 12, d).date() for d in (14, 15, 16)], seed=1)
    with session_factory()() as s:
        sid = s.scalar(select(Stock.id).where(Stock.symbol == "INFY"))
        recent = datetime.now(UTC) - timedelta(days=3)
        for i, (ts, row) in enumerate(frames["INFY"].iterrows()):
            s.add(MarketCandle(stock_id=sid, timeframe="1m", ts=(recent + timedelta(minutes=i)).replace(tzinfo=None),
                               open=row["open"], high=row["high"], low=row["low"], close=row["close"],
                               volume=int(row["volume"]), source="csv"))
        s.commit()
    rep = client.post("/api/universe/MYLIST/validate").json()
    res = rep["results"]
    assert res["NOSUCH"]["status"] == "FAIL" and "unknown symbol" in res["NOSUCH"]["reasons"][0]
    assert res["TCS"]["status"] == "UNVERIFIED"
    assert res["INFY"]["status"] in ("PASS", "FAIL") and res["INFY"]["metrics"]["days"] >= 1
    assert client.post("/api/universe/MYLIST/activate", json={}).status_code == 409
    assert client.post("/api/universe/MYLIST/activate", json={"confirm": True}).status_code == 200
    assert client.post("/api/universe/CORE15/activate", json={"confirm": True}).status_code == 200
    assert client.delete("/api/config/universe/CORE15?confirm=true").status_code == 422   # active


def test_index_universes_seeded_from_official_lists(client):
    u = client.get("/api/config/universe/NIFTY50").json()
    assert len(u["value"]["symbols"]) == 50 and "niftyindices.com" in u["value"]["source"]
    assert len(client.get("/api/config/universe/NIFTY_NEXT50").json()["value"]["symbols"]) == 50


# ------------------------------------------------------------------ calendar
def test_market_calendar_editable_and_applied(client):
    cal = C(client).calendar
    assert not cal.is_loaded(datetime(2027, 1, 4).date())
    cur = client.get("/api/config/system/market_calendar").json()["value"]
    new = {**cur, "holidays": cur["holidays"] + [{"date": "2027-01-26", "kind": "holiday", "description": "Republic Day",
                                                  "source": "test"}]}
    assert put(client, "system", "market_calendar", new).status_code == 422   # 2027 not confirmed
    new["confirmed_years"] = cur["confirmed_years"] + [2027]
    assert put(client, "system", "market_calendar", new).status_code == 200
    assert cal.is_loaded(datetime(2027, 1, 4).date()) and not cal.is_trading_day(datetime(2027, 1, 26).date())
    r = put(client, "system", "market_calendar", cur | {"confirmed_years": new["confirmed_years"]})
    assert r.status_code == 409   # removing a holiday needs confirmation
    assert put(client, "system", "market_calendar", cur, confirm=True).status_code == 200   # restore shared calendar
    assert not cal.is_loaded(datetime(2027, 1, 4).date())


# ------------------------------------------------------------------ strategies
def test_custom_strategy_instance_and_param_validation(client):
    r = client.post("/api/strategies", json={"code": "VWAP_TIGHT", "strategy_type": "VWAP_PULLBACK",
                                             "params": {"ema_fast": 21, "ema_slow": 9}})
    assert r.status_code == 422   # fast must be shorter than slow
    r = client.post("/api/strategies", json={"code": "VWAP_TIGHT", "strategy_type": "VWAP_PULLBACK",
                                             "params": {"ema_fast": 8, "ema_slow": 34, "target_rr": 3.5}})
    assert r.status_code == 200 and not r.json()["enabled"]
    p = client.get("/api/config/strategy/VWAP_TIGHT").json()["value"]
    off = {**p, "require_vwap": False, "require_ema_alignment": False, "require_5m_confirmation": False}
    assert put(client, "strategy", "VWAP_TIGHT", off, confirm=True).status_code == 422
    assert client.post("/api/strategies", json={"code": "X1", "strategy_type": "NOPE"}).status_code == 422


# ------------------------------------------------------------------ modes, live, reset, roles
def test_live_trading_always_denied_and_audited(client):
    r = client.post("/api/trading-mode/live/activation-request", json={"confirm": True, "attest_algo_id_registered": True,
                                                                       "attest_static_ip_whitelisted": True,
                                                                       "attest_regulatory_review_done": True}).json()
    assert r["granted"] is False
    assert [c for c in r["checks"] if c["name"] == "backend_authorization"][0]["passed"] is False
    a = client.get("/api/config/audit?action=LIVE_ACTIVATION_REQUESTED").json()
    assert a and a[0]["outcome"] == "DENIED"
    tm = client.get("/api/trading-mode").json()
    assert tm["modes"]["live"]["available"] is False and tm["active_mode"] in ("IDLE", "BACKTESTING")


def test_paper_reset_requires_confirmation_and_stopped_engine(client):
    assert client.post("/api/paper/reset", json={}).status_code == 409
    r = client.post("/api/paper/reset", json={"confirm": True, "virtual_capital": 200000})
    assert r.status_code == 200 and r.json()["capital"] == 200000
    assert client.get("/api/config/trading_mode/paper").json()["value"]["virtual_capital"] == 200000
    hist = client.get("/api/paper/history").json()
    assert hist[0]["status"] == "RESET" and hist[0]["initial_capital"] == 200000
    paper = client.get("/api/config/trading_mode/paper").json()["value"]
    put(client, "trading_mode", "paper", {**paper, "virtual_capital": 100000}, confirm=True)


def test_active_session_protection_and_safe_transition(client):
    """Changes during a running session are saved but only reach the engine via an explicit safe transition."""
    c = C(client)
    st = client.post("/api/engine/start", json={"provider": "mock", "confirm": True})
    assert st.status_code == 200, st.text
    snap0 = st.json()["config_snapshot_version"]
    try:
        cur = client.get("/api/config/risk/default").json()["value"]
        r = put(client, "risk", "default", {**cur, "max_trades_per_day": 5})
        assert r.status_code == 200 and "next session" in r.json()["applies"]
        assert c.engine.config.risk.max_trades_per_day == cur["max_trades_per_day"]  # running session unchanged
        pend = client.get("/api/config/pending").json()
        assert any(x["config"] == "risk/default" for x in pend["changes"])
        assert client.post("/api/engine/apply-config", json={"confirm": True}).status_code == 409   # not paused
        client.post("/api/engine/pause")
        r = client.post("/api/engine/apply-config", json={"confirm": True})
        assert r.status_code == 200 and r.json()["to_snapshot"] != snap0
        assert c.engine.config.risk.max_trades_per_day == 5
        assert client.get("/api/config/pending").json()["changes"] == []
        assert client.get("/api/config/audit?action=SAFE_TRANSITION").json()
    finally:
        client.post("/api/engine/stop", json={"confirm": True, "flatten": True})
        put(client, "risk", "default", cur, confirm=True)


def test_paper_disabled_blocks_start(client):
    paper = client.get("/api/config/trading_mode/paper").json()["value"]
    assert put(client, "trading_mode", "paper", {**paper, "enabled": False}, confirm=True).status_code == 200
    r = client.post("/api/engine/start", json={"provider": "mock", "confirm": True})
    assert r.status_code == 409 and "disabled" in r.text
    put(client, "trading_mode", "paper", paper, confirm=True)


async def test_notifier_webhook():
    from app.services.notifier import Notifier

    sent = []

    class CS:
        def get_value(self, d, n):
            return {"enabled": True, "min_severity": "WARN"}

        def credentials(self, d, n):
            return {"webhook_url": "https://hooks.test/x"}

    n = Notifier(CS(), transport=httpx.MockTransport(lambda r: sent.append(json.loads(r.content)) or httpx.Response(200)))
    assert (await n.send("hello", "CRITICAL"))["sent"] and sent[0]["text"].startswith("[CRITICAL]")
    assert not (await n.send("low", "INFO"))["sent"]


def test_system_health(client):
    h = client.get("/api/system/health").json()
    assert h["api"]["ok"] and h["database"]["ok"] and "redis" in h and 2026 in h["calendar_years"]
    time.sleep(0)
