"""API, WebSocket, end-to-end engine (synthetic replay), restart recovery, validation and failure modes."""
import asyncio
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.database.models import AgentDecision, AgentRun, Order, PaperTradingSession, Trade, TradingSignal
from app.market_data.mock_provider import generate_synthetic_history

DAYS = [date(2026, 12, 14), date(2026, 12, 15)]
SYMS = ["RELIANCE", "INFY", "TCS", "SBIN", "NIFTY50"]


@pytest.fixture(scope="module")
def client():
    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


def ctn(client):
    return client.app.state.container


def wait_for(pred, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.2)
    return False


def test_health_reports_paper_only(client):
    r = client.get("/api/health").json()
    assert r["execution_mode"] == "PAPER" and r["live_trading_enabled"] is False
    assert any("ADMIN_API_TOKEN" in w for w in r["warnings"])


def test_integrations_lists_missing_credentials(client):
    r = client.get("/api/system/integrations").json()
    assert "DHAN_CLIENT_ID/DHAN_ACCESS_TOKEN" in r["missing_credentials"]


def test_config_versioning(client):
    cur = client.get("/api/config/risk/default").json()
    v = {**cur["value"], "max_trades_per_day": 6}
    r = client.put("/api/config/risk/default", json={"value": v, "change_note": "test change"})
    assert r.status_code == 200 and r.json()["version"] == cur["version"] + 1
    assert client.get("/api/config/risk/default").json()["value"]["max_trades_per_day"] == 6
    assert len(client.get("/api/config/risk/default/versions").json()) >= 2
    r = client.put("/api/config/risk/default", json={"value": {**v, "max_trades_per_day": 8}, "change_note": "restore",
                                                     "confirm": True})
    assert r.status_code == 200


def test_config_rejects_invalid_and_cannot_enable_live(client):
    cur = client.get("/api/config/risk/default").json()["value"]
    bad = client.put("/api/config/risk/default", json={"value": {**cur, "risk_per_trade_pct": 50},
                                                       "change_note": "bad", "confirm": True})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "HARD_LIMIT_VIOLATION"
    sneaky = client.put("/api/config/risk/default", json={"value": {**cur, "live_trading_enabled": True},
                                                          "change_note": "try live", "confirm": True})
    assert sneaky.status_code == 422  # unknown keys are rejected; execution mode is not configurable
    live = client.get("/api/config/trading_mode/live").json()["value"]
    r = client.put("/api/config/trading_mode/live", json={"value": {**live, "enabled": True}, "change_note": "go live",
                                                          "confirm": True})
    assert r.status_code == 422
    assert client.post("/api/config/trading_mode/live/enabled", json={"enabled": True, "confirm": True}).status_code == 422
    assert client.get("/api/health").json()["live_trading_enabled"] is False


def test_strategy_versioning_and_single_enabled_rule(client):
    s = {x["name"]: x for x in client.get("/api/strategies").json()}
    assert s["VWAP_PULLBACK"]["enabled"] and not s["ORB"]["enabled"]
    p = s["VWAP_PULLBACK"]["value"]
    r = client.put("/api/config/strategy/VWAP_PULLBACK", json={"value": {**p, "target_rr": 3.5},
                                                               "change_note": "raise target to 3.5R"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"
    r = client.put("/api/config/strategy/VWAP_PULLBACK", json={"value": {**p, "target_rr": 3.5},
                                                               "change_note": "raise target to 3.5R", "confirm": True})
    assert r.status_code == 200 and r.json()["version"] == s["VWAP_PULLBACK"]["version"] + 1
    bad = client.put("/api/config/strategy/VWAP_PULLBACK", json={"value": {**p, "target_rr": 0.5},
                                                                 "change_note": "bad", "confirm": True})
    assert bad.status_code == 422
    client.put("/api/config/strategy/VWAP_PULLBACK", json={"value": p, "change_note": "restore", "confirm": True})


def test_engine_controls_require_confirmation(client):
    assert client.post("/api/engine/start", json={"mode": "synthetic_replay"}).status_code == 400


def test_end_to_end_replay_and_audit_trail(client):
    c = ctn(client)
    frames = generate_synthetic_history(SYMS, DAYS, seed=3)

    async def go():
        return await c.engine.start("synthetic_replay", replay_frames=frames)

    st = client.portal.call(go)
    assert st["state"] == "RUNNING" and st["data_source"] == "synthetic_replay" and st["simulated_clock"]
    assert wait_for(lambda: c.engine.replay_done, 300), c.engine.status()
    st = client.get("/api/engine/status").json()
    assert st["counters"]["bars"] > 1500 and st["counters"]["errors"] == 0, st
    assert st["portfolio"]["open_positions"] == 0  # flat after replay (no overnight)
    sf = c.validation.sf
    with sf() as s:
        runs = s.scalar(select(func.count(AgentRun.id)))
        decs = s.scalar(select(func.count(AgentDecision.id)))
        sigs = s.scalar(select(func.count(TradingSignal.id)))
        orders = s.scalars(select(Order)).all()
        trades = s.scalars(select(Trade)).all()
        assert runs > 0 and decs >= runs * 3 and sigs == s.scalar(select(func.count(func.distinct(AgentRun.signal_key))))
        assert all(o.is_paper for o in orders)
        sess_snap = s.get(PaperTradingSession, c.engine.session_id).trading_config_version
        assert sess_snap and st["config_snapshot_version"] == sess_snap
        for t in trades:
            assert t.data_source == "synthetic_replay" and t.charges > 0
            assert t.config_snapshot_version == sess_snap          # exact configuration used for the trade
        assert all(r.config_snapshot_version == sess_snap for r in s.scalars(select(AgentRun)).all())
        assert all(x.config_snapshot_version == sess_snap for x in s.scalars(select(TradingSignal)).all())
    # API views
    assert len(client.get("/api/agents/overview").json()) == 7
    runs_api = client.get("/api/agents/runs?limit=5").json()
    assert runs_api
    detail = client.get(f"/api/agents/runs/{runs_api[0]['id']}").json()
    assert {w["agent"] for w in detail["workflow"]} >= {"market", "risk", "decision"}
    sc = client.get("/api/scanner").json()
    assert sc["rows"] and all("signal" in r for r in sc["rows"] if r.get("status") != "NO_DATA")
    assert client.get("/api/dashboard").status_code == 200
    assert client.get("/api/risk").json()["execution_mode"] == "PAPER"
    csv = client.get("/api/trades/export.csv")
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    if trades:
        td = client.get(f"/api/trades/{trades[0].id}").json()
        assert td["orders"] and td["decision_run_id"]
    # replay sessions are never validation-eligible
    with sf() as s:
        assert not s.get(PaperTradingSession, c.engine.session_id).is_validation_eligible
    client.portal.call(lambda: c.engine.stop(flatten=True))
    assert c.engine.state == "STOPPED"


def test_restart_recovery_restores_open_position(client):
    """Simulate a crash with an open position, then resume the session from the database."""
    from app.paper_trading.engine import TradingEngine, mark_interrupted_sessions

    c = ctn(client)
    frames = generate_synthetic_history(SYMS, [date(2026, 12, 16)], seed=9)
    client.portal.call(lambda: c.engine.start("synthetic_replay", replay_frames=frames))
    eng = c.engine
    assert wait_for(lambda: eng.replay_done, 300)
    sid = eng.session_id
    # inject an open position directly through the broker (as if mid-session), persisted via the store
    b = eng.broker
    from datetime import datetime

    from app.core.clock import IST
    t = datetime(2026, 12, 16, 11, 0, tzinfo=IST)
    eng.clock._now = t
    b.kill_switch = False
    b.submit_entry(client_order_id="E-recovery", symbol="INFY", side="LONG", quantity=10, ref_price=1600, stop=1590,
                   target=1630, signal_key="recovery-test")
    b.on_bar("INFY", t, 1600, 1601, 1599, 1600.5, 100_000)
    assert len(b.open_positions()) == 1
    # crash: abandon the engine object without stopping
    eng.state = "STOPPED"
    with c.validation.sf() as s:
        s.get(PaperTradingSession, sid).status = "RUNNING"
        s.commit()
    assert sid in mark_interrupted_sessions(c.validation.sf)
    new = TradingEngine(c.settings, c.validation.sf, c.bus, c.kv, c.news, c.calendar)
    client.portal.call(lambda: new.start("synthetic_replay", replay_frames=frames, resume_session_id=sid))
    try:
        pos = new.broker.open_positions()
        assert len(pos) == 1 and pos[0].symbol == "INFY" and pos[0].open_quantity == 10
        assert {o.purpose for o in new.broker.active_orders()} >= {"STOP", "TARGET"}
        assert new.broker.reconcile() == []
    finally:
        new.state = "RUNNING"
        client.portal.call(lambda: new.stop(flatten=True))


def test_validation_cannot_start_on_mock_data(client):
    r = client.get("/api/validation/readiness").json()
    assert r["ready"] is False
    names = {x["name"]: x for x in r["checks"]}
    assert names["real_market_data_source"]["passed"] is False
    assert client.post("/api/validation/start", json={"confirm": True}).status_code == 409


def test_validation_reports_and_milestones(client):
    from app.validation.program import milestone_for

    assert milestone_for(5)["name"].startswith("Verify")
    assert milestone_for(55)["name"].startswith("Final")
    rep = ctn(client).validation.daily_report(date(2026, 12, 15), session_ids=[])
    assert rep["day"]["trades"] == 0 and "agents" in rep


def test_backtest_api_synthetic(client):
    r = client.post("/api/backtests", json={"kind": "single", "data_source": "synthetic", "symbols": ["RELIANCE", "NIFTY50"],
                                            "synthetic_days": 3})
    assert r.status_code == 200 and "SYNTHETIC" in r.json()["warning"]
    bid = r.json()["backtest_ids"]["main"]
    assert wait_for(lambda: client.get(f"/api/backtests/{bid}").json()["status"] != "RUNNING", 120)
    b = client.get(f"/api/backtests/{bid}").json()
    assert b["status"] == "COMPLETED", b.get("error")
    assert b["metrics"]["reconciliation_issues"] == []


def test_backtest_api_csv_missing(client):
    r = client.post("/api/backtests", json={"data_source": "csv", "symbols": ["NOPE"]})
    assert r.status_code == 422


def test_websocket_stream(client):
    with client.websocket_connect("/ws") as ws:
        hello = ws.receive_json()
        assert hello["topic"] == "hello" and hello["data"]["engine"]["execution_mode"] == "PAPER"
        ctn(client).bus.publish("test", {"x": 1})
        msg = ws.receive_json()
        assert msg["topic"] == "test" and msg["data"] == {"x": 1}
        ws.send_text("ping")
        assert ws.receive_json()["topic"] == "pong"


def test_admin_token_enforced(monkeypatch, client):
    from pydantic import SecretStr

    s = ctn(client).settings
    monkeypatch.setattr(s, "admin_api_token", SecretStr("secret"))
    monkeypatch.setattr(s, "operator_api_token", SecretStr("op"))
    from app.core import security

    monkeypatch.setattr(security, "get_settings", lambda: s)
    assert client.post("/api/engine/pause").status_code == 401
    assert client.post("/api/engine/pause", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.post("/api/engine/pause", headers={"X-Admin-Token": "secret"}).status_code == 409  # authorised, engine stopped
    assert client.post("/api/engine/pause", headers={"X-Admin-Token": "op"}).status_code == 409    # operator may control
    cur = client.get("/api/config/risk/default").json()["value"]
    r = client.put("/api/config/risk/default", headers={"X-Admin-Token": "op"},
                   json={"value": cur, "change_note": "operator tries config"})
    assert r.status_code == 403                                                                   # but not configure


def test_database_failure_surfaces_in_health(client, monkeypatch):
    import app.api.routes_system as rs

    monkeypatch.setattr(rs, "db_healthy", lambda: (False, "OperationalError"))
    assert client.get("/api/health").json()["status"] == "degraded"


def test_market_closed_rejects_entries():
    from datetime import UTC, datetime

    from app.core.clock import Clock, get_calendar
    from app.core.trading_config import ExecutionModel
    from app.execution.paper_broker import PaperBroker

    cal = get_calendar()
    b = PaperBroker(100_000, ExecutionModel(), Clock(), is_market_open=cal.is_market_open)
    b.clock.now = lambda: datetime(2026, 12, 25, 5, 0, tzinfo=UTC)  # Christmas
    o = b.submit_entry(client_order_id="x", symbol="INFY", side="LONG", quantity=1, ref_price=1600, stop=1590, target=1630)
    assert o.reject_reason == "MARKET_CLOSED"


def test_asyncio_loop_ok():
    assert asyncio.get_event_loop_policy() is not None
