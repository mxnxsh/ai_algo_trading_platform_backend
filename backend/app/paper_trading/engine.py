"""Live paper-trading engine. Orchestrates data → candles → features → agents → PaperBroker.

States: STOPPED → RUNNING ⇄ PAUSED; any → HALTED (kill switch). PAUSED blocks new entries but keeps
monitoring and exits running. Orders are only ever sent to the PaperBroker.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path

import pandas as pd
from sqlalchemy import func, select

from app.agents.context import StockMeta
from app.agents.graph import build_trade_graph, evaluate
from app.agents.monitoring_agent import BarView, PositionView, monitor_position
from app.agents.schemas import EvaluationRequest, Side
from app.core.clock import IST, CalendarNotLoadedError, Clock, SimulatedClock, as_db, from_db, to_ist
from app.core.trading_config import TradingConfig
from app.database.models import (
    AgentRun,
    DailyPnl,
    MarketCandle,
    Order,
    PaperTradingSession,
    RiskEvent,
    Stock,
    Trade,
    ValidationProgram,
)
from app.execution.gateway import ExecutionGateway
from app.execution.paper_broker import PaperBroker
from app.market_data.base import Candle, DataSource, MarketDataProvider, Tick
from app.market_data.candles import CandleAggregator
from app.market_data.validation import validate_tick_timestamp
from app.paper_trading.context import PaperAgentContext
from app.paper_trading.store import BrokerStore
from app.portfolio.tracker import DailyRiskTracker
from app.scanner.scanner import snapshot_row
from app.services.config_service import active_strategy, active_trading_config
from app.strategies.registry import build_strategy

log = logging.getLogger(__name__)
WINDOW = 800  # ~2 sessions: enough for EMA convergence, session VWAP and 5m EMA21


class EngineState(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    HALTED = "HALTED"


class EngineError(RuntimeError):
    pass


class TradingEngine:
    def __init__(self, settings, session_factory, bus, kv, news_service=None, calendar=None, on_day_closed=None):
        self.settings = settings
        self.sf = session_factory
        self.bus = bus
        self.kv = kv
        self.news = news_service
        self.calendar = calendar
        self.on_day_closed = on_day_closed
        self.state = EngineState.STOPPED
        self.session_id: int | None = None
        self.data_source: str | None = None
        self.provider: MarketDataProvider | None = None
        self.broker: PaperBroker | None = None
        self.tracker: DailyRiskTracker | None = None
        self.ctx: PaperAgentContext | None = None
        self.clock: Clock = Clock()
        self.config: TradingConfig = TradingConfig()
        self.config_version = 0
        self.strategy = None
        self.windows: dict[str, pd.DataFrame] = {}
        self.scanner: dict[str, dict] = {}
        self.meta: dict[str, StockMeta] = {}
        self.aggregator = CandleAggregator()
        self._task: asyncio.Task | None = None
        self._saver_cm = None
        self.checkpointer = None
        self.graph = None
        self.current_day: date | None = None
        self.counters = {"ticks": 0, "bars": 0, "invalid_ticks": 0, "duplicate_bars": 0, "evaluations": 0,
                         "approved": 0, "rejected": 0, "waits": 0, "errors": 0}
        self.last_bar_at: datetime | None = None
        self.pause_reason: str | None = None
        self.last_error: str | None = None
        self.replay_done = False
        self._eod_flattened: date | None = None

    # ------------------------------------------------------------------ lifecycle
    def _load_config(self) -> None:
        with self.sf() as s:
            self.config_version, self.config = active_trading_config(s)
            st, sc = active_strategy(s)
            self.strategy = build_strategy(st.code, sc.params, sc.version)
            self.strategy_code, self.strategy_version = st.code, sc.version
            stocks = s.scalars(select(Stock).where(Stock.symbol.in_(self.config.watchlist + ["NIFTY50"]))).all()
            self.meta = {x.symbol: StockMeta(x.symbol, x.sector, x.tick_size, x.intraday_short_allowed) for x in stocks}
            self.security_ids = {x.symbol: (x.dhan_security_id, x.dhan_segment) for x in stocks if x.dhan_security_id}

    def _market_open(self, ts: datetime) -> bool:
        if isinstance(self.clock, SimulatedClock):
            t = to_ist(ts).time()
            return t >= datetime.strptime("09:15", "%H:%M").time() and t < datetime.strptime("15:30", "%H:%M").time()
        try:
            return self.calendar.is_market_open(ts)
        except CalendarNotLoadedError:
            return False

    def _build_provider(self, mode: str, replay_frames: dict | None):
        from app.market_data.mock_provider import MockMarketDataProvider

        symbols = self.config.watchlist + ["NIFTY50"]
        if mode == "mock":
            self.clock = Clock()
            return MockMarketDataProvider(self.clock, seed=self.settings.mock_seed), DataSource.MOCK
        if mode in ("csv_replay", "synthetic_replay"):
            from app.market_data.csv_provider import CsvReplayProvider, read_candle_csv

            frames = replay_frames
            if frames is None and mode == "csv_replay":
                path = self.settings.csv_replay_path
                if not path or not Path(path).exists():
                    raise EngineError("CSV_REPLAY_PATH is not set or does not exist")
                frames = {}
                p = Path(path)
                for f in ([p] if p.is_file() else sorted(p.glob("*.csv"))):
                    frames.update(read_candle_csv(f))
            if frames is None:
                from app.market_data.mock_provider import generate_synthetic_history

                today = datetime.now(UTC).astimezone(IST).date()
                days, d = [], today
                while len(days) < 2:
                    d -= timedelta(days=1)
                    if d.weekday() < 5:
                        days.append(d)
                frames = generate_synthetic_history(symbols, sorted(days), seed=self.settings.mock_seed)
            start = min(f.index[0] for f in frames.values() if len(f)).to_pydatetime()
            self.clock = SimulatedClock(start)
            prov = CsvReplayProvider(frames, self.clock, speed=self.settings.csv_replay_speed)
            if mode == "synthetic_replay":
                from app.market_data.base import ProviderStatus

                prov.status = ProviderStatus(name="synthetic_replay", source=DataSource.SYNTHETIC,
                                             details={"warning": "SYNTHETIC DATA - not real market prices"})
                return prov, DataSource.SYNTHETIC
            return prov, DataSource.CSV_REPLAY
        if mode == "dhan":
            if not self.settings.dhan_configured:
                raise EngineError("Dhan credentials missing (DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN)")
            from app.market_data.dhan import DhanMarketDataProvider

            if not self.security_ids:
                raise EngineError("no Dhan security ids; run scripts/sync_dhan_instruments.py")
            self.clock = Clock()
            self.calendar.ensure_loaded(self.clock.now_ist().date())
            return DhanMarketDataProvider(self.settings.dhan_client_id.get_secret_value(),
                                          self.settings.dhan_access_token.get_secret_value(), self.security_ids,
                                          ist_epoch=self.settings.dhan_ltt_is_ist_epoch), DataSource.DHAN
        raise EngineError(f"unknown market data mode {mode}")

    async def start(self, mode: str | None = None, replay_frames: dict | None = None,
                    resume_session_id: int | None = None, notes: str | None = None) -> dict:
        if self.state not in (EngineState.STOPPED,):
            raise EngineError(f"engine is {self.state}")
        self.state = EngineState.STARTING
        self.windows, self.scanner, self.aggregator = {}, {}, CandleAggregator()
        self.counters = {k: 0 for k in self.counters}
        self.last_error, self.pause_reason, self._eod_flattened = None, None, None
        try:
            self._load_config()
            mode = mode or self.settings.market_data_mode
            self.provider, source = self._build_provider(mode, replay_frames)
            label = "synthetic_replay" if mode == "synthetic_replay" else str(source)
            self.data_source = label
            now = self.clock.now()
            with self.sf() as s:
                prog = s.scalar(select(ValidationProgram).where(ValidationProgram.status == "ACTIVE"))
                if resume_session_id:
                    sess = s.get(PaperTradingSession, resume_session_id)
                    if sess is None:
                        raise EngineError("session not found")
                    sess.status = "RUNNING"
                    sess.notes = (sess.notes or "") + f"\nresumed {now.isoformat()}"
                else:
                    sess = PaperTradingSession(
                        status="RUNNING", data_source=label, started_at=as_db(now),
                        trading_config_version=self.config_version, strategy_code=self.strategy_code,
                        strategy_version=self.strategy_version,
                        validation_program_id=prog.id if (prog and label == "dhan") else None,
                        is_validation_eligible=bool(prog and label == "dhan"), notes=notes)
                    s.add(sess)
                s.commit()
                self.session_id = sess.id
            events_store = BrokerStore(self.sf, self.session_id, label, self.strategy_code, self.strategy_version,
                                       bus=self.bus, on_trade_closed=self._on_trade_closed)
            self.broker = PaperBroker(self.config.risk.virtual_capital, self.config.execution, self.clock,
                                      is_market_open=self._market_open,
                                      tick_size=lambda sym: self.meta.get(sym, StockMeta(sym)).tick_size,
                                      listener=events_store)
            events_store.broker = self.broker
            recovery = events_store.restore(self.broker) if resume_session_id else None
            self.tracker = DailyRiskTracker(self.broker)
            self.current_day = to_ist(now).date()
            self.tracker.roll(self.current_day)
            if resume_session_id:
                self._restore_day_stats()
            gateway = ExecutionGateway(self.broker, lambda: self.config, self.tracker.account_state,
                                       lambda sym: self.meta.get(sym, StockMeta(sym)))
            self.ctx = PaperAgentContext(self.config, self.strategy, now=self.clock.now,
                                         account=self.tracker.account_state, meta=self.meta,
                                         quote=lambda sym: self.provider.latest_quote(sym), news=self._news_query,
                                         session_factory=self.sf, session_id=self.session_id, kv=self.kv,
                                         bus=self.bus, gateway=gateway)
            await self._open_checkpointer()
            self.graph = build_trade_graph(self.ctx, timeout=self.settings.agent_timeout_seconds,
                                           news_timeout=self.settings.news_agent_timeout_seconds,
                                           retries=self.settings.agent_max_retries, checkpointer=self.checkpointer)
            if resume_session_id:
                await self._recover_runs()
            await self._warmup(mode)
            await self.provider.connect(self.config.watchlist + ["NIFTY50"])
            self.state = EngineState.RUNNING
            self.replay_done = False
            self._task = asyncio.create_task(self._run())
            self._risk_event("ENGINE_STARTED", "INFO", detail={"data_source": label, "recovery": recovery,
                                                                  "config_version": self.config_version,
                                                                  "strategy_version": self.strategy_version})
            self._publish_status()
            return self.status()
        except Exception as e:
            self.state = EngineState.STOPPED
            self.last_error = f"{type(e).__name__}: {e}"
            await self._close_checkpointer()
            raise

    async def _open_checkpointer(self) -> None:
        try:
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            path = Path(self.settings.data_dir) / "checkpoints" / "graph.sqlite"
            path.parent.mkdir(parents=True, exist_ok=True)
            self._saver_cm = AsyncSqliteSaver.from_conn_string(str(path))
            self.checkpointer = await self._saver_cm.__aenter__()
        except Exception as e:  # checkpointing is a recovery aid; the DB audit trail is authoritative
            log.warning("checkpointer unavailable: %s", e)
            self.checkpointer, self._saver_cm = None, None

    async def _close_checkpointer(self) -> None:
        if self._saver_cm is not None:
            try:
                await self._saver_cm.__aexit__(None, None, None)
            except Exception:
                pass
        self._saver_cm, self.checkpointer = None, None

    async def stop(self, flatten: bool = True, reason: str = "user stop") -> dict:
        if self.state == EngineState.STOPPED:
            return self.status()
        if flatten and self.broker:
            self.broker.flatten_all("SESSION_STOP")
            for _ in range(20):  # give exits a chance to fill on incoming data
                if not self.broker.open_positions():
                    break
                await asyncio.sleep(0.25)
        self.state = EngineState.STOPPED
        if self.provider:
            await self.provider.close()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._write_daily_pnl()
        with self.sf() as s:
            sess = s.get(PaperTradingSession, self.session_id)
            if sess:
                sess.status = "STOPPED"
                sess.stopped_at = as_db(self.clock.now())
                s.commit()
        left = len(self.broker.open_positions()) if self.broker else 0
        if left:
            self._risk_event("UNCLOSED_POSITIONS_AT_STOP", "CRITICAL", detail={"open_positions": left})
        self._risk_event("ENGINE_STOPPED", "INFO", detail={"reason": reason, "flatten": flatten})
        await self._close_checkpointer()
        self._publish_status()
        return self.status()

    def pause(self, reason: str = "user pause") -> dict:
        if self.state != EngineState.RUNNING:
            raise EngineError(f"cannot pause from {self.state}")
        self.state, self.pause_reason = EngineState.PAUSED, reason
        self.tracker.manual_pause = True
        self._session_update(status="PAUSED", pause_reason=reason)
        self._risk_event("ENGINE_PAUSED", "INFO", detail={"reason": reason})
        self._publish_status()
        return self.status()

    def resume(self) -> dict:
        if self.state != EngineState.PAUSED:
            raise EngineError(f"cannot resume from {self.state}")
        self.state, self.pause_reason = EngineState.RUNNING, None
        self.tracker.manual_pause = False
        self._session_update(status="RUNNING", pause_reason=None)
        self._risk_event("ENGINE_RESUMED", "INFO")
        self._publish_status()
        return self.status()

    def kill_switch(self, active: bool, flatten: bool = True) -> dict:
        if self.broker is None:
            raise EngineError("engine not running")
        self.broker.kill_switch = active
        if active:
            if flatten:
                self.broker.flatten_all("KILL_SWITCH")
            self.state = EngineState.HALTED
            self._risk_event("KILL_SWITCH_ON", "CRITICAL", detail={"flatten": flatten})
        else:
            self.state = EngineState.PAUSED
            self.tracker.manual_pause = True
            self.pause_reason = "kill switch released; resume explicitly"
            self._risk_event("KILL_SWITCH_OFF", "WARN")
        self._session_update(kill_switch=active, status=str(self.state))
        self._publish_status()
        return self.status()

    # ------------------------------------------------------------------ main loop
    async def _run(self) -> None:
        hb = asyncio.create_task(self._heartbeat())
        try:
            async for ev in self.provider.stream():
                if self.state in (EngineState.STOPPED, EngineState.STARTING):
                    break
                try:
                    if ev.kind == "tick":
                        await self._on_tick(ev.tick)
                    elif ev.kind == "candle":
                        await self._on_candle(ev.candle, from_replay=True)
                except Exception as e:
                    self.counters["errors"] += 1
                    self.last_error = f"{type(e).__name__}: {e}"
                    log.exception("engine event error")
            if isinstance(self.clock, SimulatedClock):
                self.replay_done = True
                await self._end_of_day(force=True)
                self._risk_event("REPLAY_COMPLETED", "INFO")
                self._publish_status()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            log.exception("engine loop crashed")
            self._risk_event("ENGINE_LOOP_CRASHED", "CRITICAL", detail={"error": self.last_error})
        finally:
            hb.cancel()

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                now = self.clock.now()
                if not isinstance(self.clock, SimulatedClock):
                    for c in self.aggregator.flush_until(now - timedelta(seconds=2)):
                        await self._on_candle(c, from_replay=False)
                    await self._housekeeping(now)
                self._session_update(last_heartbeat=as_db(datetime.now(UTC)))
                self._publish_status()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("heartbeat error")

    async def _on_tick(self, t: Tick) -> None:
        self.counters["ticks"] += 1
        bad = validate_tick_timestamp(t.ts, t.received_at or t.ts)
        if bad:
            self.counters["invalid_ticks"] += 1
            return
        if self.state != EngineState.STOPPED and self._market_open(t.ts):
            self.broker.on_tick(t.symbol, t.ts, t.ltp, t.bid, t.ask, t.bid_qty, t.ask_qty)
        for c in self.aggregator.on_tick(t):
            await self._on_candle(c, from_replay=False)

    async def _housekeeping(self, now: datetime) -> None:
        d = to_ist(now).date()
        if self.current_day != d:
            # no overnight positions: anything still open at a day boundary is force-closed
            await self._end_of_day(force=True)
            self.current_day = d
            self.tracker.roll(d)
        t = to_ist(now).time()
        if t >= self.config.session.square_off_at and self._eod_flattened != d and self.broker.open_positions():
            self.broker.flatten_all("EOD_SQUARE_OFF")
            self._eod_flattened = d
            self._risk_event("EOD_SQUARE_OFF", "INFO")

    async def _on_candle(self, c: Candle, from_replay: bool) -> None:
        sym = c.symbol
        w = self.windows.get(sym)
        ts = pd.Timestamp(c.ts)
        if w is not None and len(w) and ts <= w.index[-1]:
            self.counters["duplicate_bars"] += 1
            return
        if isinstance(self.clock, SimulatedClock):
            await self._housekeeping(c.ts + timedelta(minutes=1))
        self.counters["bars"] += 1
        self.last_bar_at = c.ts + timedelta(minutes=1)
        self._persist_candle(c)
        row = pd.DataFrame({"open": [c.open], "high": [c.high], "low": [c.low], "close": [c.close], "volume": [c.volume]},
                           index=pd.DatetimeIndex([ts]))
        w = row if w is None or w.empty else pd.concat([w, row]).iloc[-WINDOW:]
        self.windows[sym] = w
        if from_replay and self.state != EngineState.STOPPED:
            self.broker.on_bar(sym, c.ts, c.open, c.high, c.low, c.close, c.volume)
        if len(w) < 2:
            return
        feats = self.strategy.prepare(w)
        self.ctx.set_frame(sym, feats)
        if sym == "NIFTY50":
            return
        now = self.clock.now()
        m = self.meta.get(sym, StockMeta(sym))
        q = self.provider.latest_quote(sym)
        self.scanner[sym] = snapshot_row(sym, feats, self.strategy, q, now, self.data_source,
                                         self.config.agents.max_bar_age_seconds, m.tick_size,
                                         self.config.risk.allow_short and m.shortable)
        self.bus.publish("scanner", self.scanner[sym])
        self._monitor(sym, feats)
        self.tracker.mark_equity()
        if self.state == EngineState.RUNNING and self._market_open(now):
            await self._evaluate(sym, feats)

    def _persist_candle(self, c: Candle) -> None:
        try:
            with self.sf() as s:
                sid = s.scalar(select(Stock.id).where(Stock.symbol == c.symbol))
                if sid is None:
                    return
                exists = s.scalar(select(MarketCandle.id).where(MarketCandle.stock_id == sid, MarketCandle.timeframe == "1m",
                                                                MarketCandle.ts == as_db(c.ts)))
                if exists:
                    return
                s.add(MarketCandle(stock_id=sid, timeframe="1m", ts=as_db(c.ts), open=c.open, high=c.high, low=c.low,
                                   close=c.close, volume=c.volume, source=str(c.source)))
                s.commit()
        except Exception:
            log.exception("candle persist failed")

    def _monitor(self, sym: str, feats: pd.DataFrame) -> None:
        r = feats.iloc[-1]
        i = len(feats) - 1
        now = self.clock.now()
        for p in self.broker.open_positions():
            if p.symbol != sym:
                continue
            ev = self.strategy.evaluate_row(sym, feats, i)
            opp = ev.side is not None and ev.side != p.side
            mon = monitor_position(
                PositionView(p.position_id, p.symbol, p.side, p.open_quantity, p.avg_entry_price, p.initial_stop,
                             p.stop_loss, p.target_price, p.opened_at, p.max_favorable_price,
                             self.meta.get(sym, StockMeta(sym)).tick_size),
                BarView(now, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                        None if pd.isna(r["atr14"]) else float(r["atr14"]), opp),
                now, self.config, self.strategy.params.model_dump())
            self.bus.publish("monitoring", mon.model_dump(mode="json"))
            if mon.action == "EXIT":
                self.broker.exit_position(p.position_id, mon.reason)
            elif mon.action == "MODIFY_STOP" and mon.new_stop:
                self.broker.modify_stop(p.position_id, mon.new_stop)

    async def _evaluate(self, sym: str, feats: pd.DataFrame) -> None:
        i = len(feats) - 1
        bar_ts = feats.index[i].to_pydatetime()
        bar_close = bar_ts + timedelta(minutes=1)
        now = self.clock.now()
        reqs = []
        for key, (old, att) in list(self.ctx.waits.items()):
            if old.symbol == sym:
                reqs.append(old.model_copy(update={"run_id": str(uuid.uuid4()), "attempt": att + 1, "bar_ts": bar_ts,
                                                   "bar_close_ts": bar_close, "decision_time": now}))
        m = self.meta.get(sym, StockMeta(sym))
        ev = self.strategy.evaluate_row(sym, feats, i, m.tick_size, self.config.risk.allow_short and m.shortable)
        if ev.side:
            key = f"{sym}|{self.strategy_code}|v{self.strategy_version}|{pd.Timestamp(bar_ts).isoformat()}|{ev.side}"
            req = EvaluationRequest(run_id=str(uuid.uuid4()), signal_key=key, symbol=sym, side_hint=Side(ev.side),
                                    strategy_code=self.strategy_code, strategy_version=self.strategy_version,
                                    bar_ts=bar_ts, bar_close_ts=bar_close, decision_time=now,
                                    mode="replay" if isinstance(self.clock, SimulatedClock) else "paper",
                                    data_source=self.data_source)
            if self.ctx.register_signal(req, ev.entry_ref, ev.stop, ev.target):
                reqs.append(req)
            else:
                self._risk_event("DUPLICATE_SIGNAL_SUPPRESSED", "INFO", symbol=sym, signal_key=key)
        for req in reqs:
            await self._run_graph(req)

    async def _run_graph(self, req: EvaluationRequest) -> None:
        self.counters["evaluations"] += 1
        started = self.clock.now()
        self.ctx.start_run(req)
        state, err = None, None
        try:
            state = await evaluate(self.graph, req)
        except Exception as e:  # any graph failure is a rejection; nothing is executed
            err = f"{type(e).__name__}: {e}"
            self.counters["errors"] += 1
            log.exception("graph run failed")
        self.ctx.finish_run(req, state or {}, started, err)
        dec = str(state["decision"].decision) if state else "REJECT"
        self.counters[{"APPROVE": "approved", "WAIT": "waits"}.get(dec, "rejected")] += 1
        if dec != "WAIT":
            self.ctx.waits.pop(req.signal_key, None)
        if dec == "APPROVE":
            self.tracker.on_entry(req.signal_key)
        self.bus.publish("decision", {"run_id": req.run_id, "symbol": req.symbol, "side": str(req.side_hint),
                                      "decision": dec, "summary": state["decision"].reasoning_summary if state else err,
                                      "failed": state["decision"].failed_checks if state else ["run_failed"],
                                      "execution": state.get("execution") if state else None})

    async def _end_of_day(self, force: bool) -> None:
        if self.broker is None or self.current_day is None:
            return
        if force:
            for p in list(self.broker.open_positions()):
                last = self.broker.last_price.get(p.symbol, p.avg_entry_price)
                self.broker.force_close(p.position_id, last, self.clock.now(), "FORCED_EOD_CLOSE")
            for o in self.broker.active_orders():
                self.broker.cancel_order(o.client_order_id, "EOD")
        self._write_daily_pnl()
        if self.on_day_closed:
            try:
                await self.on_day_closed(self.session_id, self.current_day)
            except Exception:
                log.exception("day-closed hook failed")

    def _on_trade_closed(self, p) -> None:
        if self.tracker:
            self.tracker.on_trade_closed(p.realized_pnl, p.charges)
            d = self.tracker.day
            if d and d.consecutive_losses >= self.config.risk.max_consecutive_losses:
                self._risk_event("CONSECUTIVE_LOSS_PAUSE", "WARN", symbol=p.symbol,
                                 detail={"consecutive_losses": d.consecutive_losses})
            dl = self.config.risk.daily_loss_limit_pct / 100 * min(self.config.risk.virtual_capital, d.equity_start if d else 1)
            if d and d.realized_net <= -dl:
                self._risk_event("DAILY_LOSS_LIMIT_REACHED", "CRITICAL", detail={"realized_net": d.realized_net})

    # ------------------------------------------------------------------ recovery helpers
    def _restore_day_stats(self) -> None:
        d = self.tracker.day
        lo = as_db(datetime.combine(d.day, datetime.min.time(), IST))
        with self.sf() as s:
            trades = s.scalars(select(Trade).where(Trade.session_id == self.session_id, Trade.exit_at >= lo)
                               .order_by(Trade.exit_at)).all()
            entries = s.scalar(select(func.count(Order.id)).where(Order.session_id == self.session_id,
                                                                   Order.purpose == "ENTRY", Order.submitted_at >= lo,
                                                                   Order.status != "REJECTED")) or 0
        d.entries = int(entries)
        for t in trades:
            self.tracker.on_trade_closed(t.gross_pnl, t.charges)
        d.equity_start = self.broker.equity() - d.realized_net

    async def _recover_runs(self) -> None:
        with self.sf() as s:
            runs = s.scalars(select(AgentRun).where(AgentRun.session_id == self.session_id, AgentRun.status == "RUNNING")).all()
            for r in runs:
                r.status = "ABANDONED"
                r.summary = {**(r.summary or {}), "abandoned_reason": "process restart; signal bar no longer fresh"}
            s.commit()
        if runs:
            self._risk_event("AGENT_RUNS_ABANDONED_ON_RESTART", "WARN", detail={"count": len(runs)})

    async def _warmup(self, mode: str) -> None:
        syms = self.config.watchlist + ["NIFTY50"]
        frames: dict[str, pd.DataFrame] = {}
        if mode == "mock":
            from app.market_data.mock_provider import mock_seed_history

            frames = mock_seed_history(syms, self.clock.now_ist().date(), n_days=2, seed=self.settings.mock_seed)
        elif mode == "dhan":
            from app.market_data.dhan import DhanHistoricalProvider

            prov = DhanHistoricalProvider(self.settings.dhan_client_id.get_secret_value(),
                                          self.settings.dhan_access_token.get_secret_value(), self.security_ids)
            end = self.clock.now_ist().date()
            for s in syms:
                try:
                    frames[s] = await asyncio.to_thread(prov.get_candles, s, end - timedelta(days=6), end)
                except Exception as e:
                    self._risk_event("WARMUP_HISTORY_FAILED", "WARN", symbol=s, detail={"error": type(e).__name__})
        for s, f in frames.items():
            if f is not None and len(f):
                self.windows[s] = f[["open", "high", "low", "close", "volume"]].iloc[-WINDOW:]
                if len(self.windows[s]) > 1:
                    self.ctx.set_frame(s, self.strategy.prepare(self.windows[s]))

    # ------------------------------------------------------------------ persistence/status helpers
    def _write_daily_pnl(self) -> None:
        if not self.tracker or not self.tracker.day or not self.session_id:
            return
        d = self.tracker.day
        with self.sf() as s:
            row = s.scalar(select(DailyPnl).where(DailyPnl.session_id == self.session_id, DailyPnl.trade_date == d.day))
            if row is None:
                row = DailyPnl(session_id=self.session_id, trade_date=d.day, equity_close=self.broker.equity())
                s.add(row)
            row.trades, row.wins, row.losses = d.closed, d.wins, d.losses
            row.gross_pnl, row.charges, row.net_pnl = round(d.gross, 2), round(d.charges, 2), round(d.realized_net, 2)
            row.equity_close = self.broker.equity()
            row.max_intraday_drawdown_pct = round(d.max_drawdown_pct, 3)
            s.commit()

    def _session_update(self, **kw) -> None:
        if not self.session_id:
            return
        with self.sf() as s:
            sess = s.get(PaperTradingSession, self.session_id)
            if sess:
                for k, v in kw.items():
                    setattr(sess, k, v)
                s.commit()

    def _risk_event(self, kind: str, severity: str, symbol: str | None = None, signal_key: str | None = None,
                    detail: dict | None = None) -> None:
        try:
            with self.sf() as s:
                s.add(RiskEvent(session_id=self.session_id, ts=as_db(self.clock.now()), event_type=kind, severity=severity,
                                symbol=symbol, signal_key=signal_key, detail=detail))
                s.commit()
        except Exception:
            log.exception("risk event write failed")
        self.bus.publish("risk_event", {"type": kind, "severity": severity, "symbol": symbol, "detail": detail})

    def _news_query(self, symbol: str, as_of: datetime, hours: int):
        from app.agents.context import NewsQueryResult

        if self.news is None:
            return NewsQueryResult("UNAVAILABLE", [], "news service not running")
        status = None
        if isinstance(self.clock, SimulatedClock):
            status = "UNAVAILABLE"  # replay: live news status is meaningless for historical bars
        return self.news.query(symbol, as_of, hours, status_override=status)

    def _publish_status(self) -> None:
        try:
            self.bus.publish("engine", self.status())
        except Exception:
            pass

    def status(self) -> dict:
        b = self.broker
        d = self.tracker.day if self.tracker else None
        return {
            "state": str(self.state), "session_id": self.session_id, "data_source": self.data_source,
            "is_real_data": self.data_source == "dhan", "execution_mode": "PAPER", "live_trading_enabled": False,
            "simulated_clock": isinstance(self.clock, SimulatedClock),
            "clock": self.clock.now().isoformat(), "clock_ist": self.clock.now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            "market_open": self._market_open(self.clock.now()) if self.broker else None,
            "provider": self.provider.status.to_dict() if self.provider else None,
            "kill_switch": bool(b and b.kill_switch), "pause_reason": self.pause_reason,
            "last_bar_at": self.last_bar_at.isoformat() if self.last_bar_at else None,
            "counters": self.counters, "last_error": self.last_error, "replay_done": self.replay_done,
            "config_version": self.config_version, "strategy": getattr(self, "strategy_code", None),
            "strategy_version": getattr(self, "strategy_version", None),
            "portfolio": None if b is None else {
                "initial_capital": b.initial_capital, "equity": b.equity(), "cash": round(b.cash, 2),
                "available_cash": b.available_cash(), "blocked": round(b.blocked, 2),
                "realized_gross": round(b.realized_gross, 2), "charges": round(b.charges_total, 2),
                "open_positions": len(b.open_positions()), "active_orders": len(b.active_orders())},
            "today": None if d is None else {
                "date": str(d.day), "entries": d.entries, "closed": d.closed, "wins": d.wins, "losses": d.losses,
                "realized_net": round(d.realized_net, 2), "consecutive_losses": d.consecutive_losses,
                "max_drawdown_pct": round(d.max_drawdown_pct, 3)},
        }

    def open_positions_view(self) -> list[dict]:
        if not self.broker:
            return []
        now = self.clock.now()
        out = []
        for p in self.broker.open_positions():
            last = self.broker.last_price.get(p.symbol, p.avg_entry_price)
            out.append({"position_id": p.position_id, "symbol": p.symbol, "side": p.side, "quantity": p.open_quantity,
                        "entry": p.avg_entry_price, "current_price": last, "stop_loss": p.stop_loss,
                        "initial_stop": p.initial_stop, "target": p.target_price,
                        "unrealized_pnl": round(p.unrealized(last), 2), "charges_so_far": round(p.charges, 2),
                        "holding_minutes": round((now - p.opened_at).total_seconds() / 60, 1),
                        "opened_at": p.opened_at.isoformat(), "data_source": self.data_source})
        return out


def mark_interrupted_sessions(session_factory) -> list[int]:
    """At process start: sessions left RUNNING/PAUSED were interrupted by a crash or restart."""
    with session_factory() as s:
        rows = s.scalars(select(PaperTradingSession).where(PaperTradingSession.status.in_(["RUNNING", "PAUSED", "HALTED"]))).all()
        ids = []
        for r in rows:
            r.status = "INTERRUPTED"
            r.notes = (r.notes or "") + f"\ninterrupted (detected {datetime.now(UTC).isoformat()})"
            ids.append(r.id)
        s.commit()
    return ids


__all__ = ["TradingEngine", "EngineState", "EngineError", "mark_interrupted_sessions", "from_db"]
