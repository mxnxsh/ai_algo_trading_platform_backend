"""Persists PaperBroker state to the database and restores it after a restart."""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.clock import as_db, from_db, to_ist
from app.database.models import ExecutionLog, Fill, Order, Portfolio, Position, Stock, Trade, TradingSignal
from app.execution.interfaces import (
    FillRecord,
    OrderPurpose,
    OrderSide,
    OrderStatus,
    OrderType,
    SimOrder,
    SimPosition,
)
from app.execution.paper_broker import PaperBroker

log = logging.getLogger(__name__)


class BrokerStore:
    def __init__(self, session_factory, session_id: int, data_source: str, strategy_code: str, strategy_version: int,
                 bus=None, on_trade_closed=None):
        self.sf = session_factory
        self.session_id = session_id
        self.data_source = data_source
        self.strategy_code = strategy_code
        self.strategy_version = strategy_version
        self.bus = bus
        self.on_trade_closed = on_trade_closed
        self.broker: PaperBroker | None = None
        self.snapshot_version: int | None = None
        self._stock_ids: dict[str, int] = {}

    def _stock_id(self, s, symbol: str) -> int:
        if symbol not in self._stock_ids:
            sid = s.scalar(select(Stock.id).where(Stock.symbol == symbol))
            if sid is None:
                st = Stock(symbol=symbol, name=symbol)
                s.add(st)
                s.flush()
                sid = st.id
            self._stock_ids[symbol] = sid
        return self._stock_ids[symbol]

    # ------------------------------------------------------------------ write path (broker listener)
    def __call__(self, event: str, obj) -> None:
        with self.sf() as s:
            if isinstance(obj, SimOrder):
                self._save_order(s, obj, event)
            elif isinstance(obj, SimPosition):
                self._save_position(s, obj, event)
            self._save_portfolio(s)
            s.commit()
        if self.bus:
            payload = _order_dict(obj) if isinstance(obj, SimOrder) else _position_dict(obj)
            self.bus.publish(event, payload)

    def _signal_id(self, s, key: str | None) -> int | None:
        if not key:
            return None
        return s.scalar(select(TradingSignal.id).where(TradingSignal.signal_key == key))

    def _save_order(self, s, o: SimOrder, event: str) -> None:
        row = s.scalar(select(Order).where(Order.client_order_id == o.client_order_id))
        pos_db = None
        if o.position_id:
            pos_db = s.scalar(select(Position.id).where(Position.session_id == self.session_id, Position.ref == o.position_id))
        if row is None:
            row = Order(client_order_id=o.client_order_id, session_id=self.session_id, stock_id=self._stock_id(s, o.symbol),
                        symbol=o.symbol, side=str(o.side), order_type=str(o.order_type), purpose=str(o.purpose),
                        quantity=o.quantity, status=str(o.status), submitted_at=as_db(o.submitted_at),
                        eligible_at=as_db(o.eligible_at), signal_id=self._signal_id(s, o.signal_key), is_paper=True)
            s.add(row)
        row.quantity = o.quantity
        row.filled_quantity = o.filled_quantity
        row.limit_price, row.trigger_price, row.avg_fill_price = o.limit_price, o.trigger_price, o.avg_fill_price
        row.status = str(o.status)
        row.reject_reason = o.reject_reason
        row.closed_at = as_db(o.closed_at)
        row.position_id = pos_db
        row.meta = {"signal_key": o.signal_key, "bracket_stop": o.bracket_stop, "bracket_target": o.bracket_target,
                    "oco_group": o.oco_group, "position_ref": o.position_id,
                    **{k: v for k, v in o.meta.items() if k != "features" and not k.startswith("_")}}
        s.flush()
        done = o.meta.get("_persisted_fills", 0)
        for f in o.fills[done:]:
            s.add(Fill(order_id=row.id, ts=as_db(f.ts), quantity=f.quantity, price=f.price, charges=f.charges,
                       charges_detail=f.charges_detail))
        o.meta["_persisted_fills"] = len(o.fills)
        o.db_id = row.id
        s.add(ExecutionLog(session_id=self.session_id, ts=as_db(datetime.now(UTC)), event_type=event.upper()[:32],
                           level="WARN" if event == "order_rejected" else "INFO", order_id=row.id, symbol=o.symbol,
                           message=f"{o.purpose} {o.side} {o.order_type} {o.filled_quantity}/{o.quantity} {o.status}"
                                   + (f" reason={o.reject_reason}" if o.reject_reason else ""),
                           detail={"avg_fill_price": o.avg_fill_price, "trigger": o.trigger_price, "limit": o.limit_price}))

    def _save_position(self, s, p: SimPosition, event: str) -> None:
        row = s.scalar(select(Position).where(Position.session_id == self.session_id, Position.ref == p.position_id))
        if row is None:
            row = Position(ref=p.position_id, session_id=self.session_id, stock_id=self._stock_id(s, p.symbol),
                           symbol=p.symbol, side=p.side, status=p.status, quantity=p.quantity,
                           open_quantity=p.open_quantity, avg_entry_price=p.avg_entry_price, initial_stop=p.initial_stop,
                           stop_loss=p.stop_loss, target_price=p.target_price, opened_at=as_db(p.opened_at),
                           strategy_code=p.meta.get("strategy_code", self.strategy_code),
                           strategy_version=p.meta.get("strategy_version", self.strategy_version),
                           data_source=self.data_source, signal_id=self._signal_id(s, p.signal_key),
                           config_snapshot_version=p.meta.get("config_snapshot_version", self.snapshot_version))
            s.add(row)
        row.status, row.quantity, row.open_quantity = p.status, p.quantity, p.open_quantity
        row.avg_entry_price, row.avg_exit_price = p.avg_entry_price, p.avg_exit_price
        row.stop_loss, row.target_price, row.last_price = p.stop_loss, p.target_price, p.last_price
        row.realized_pnl, row.charges, row.exit_reason = round(p.realized_pnl, 4), round(p.charges, 4), p.exit_reason
        row.closed_at = as_db(p.closed_at)
        sign = 1 if p.side == "LONG" else -1
        row.max_favorable = round((p.max_favorable_price - p.avg_entry_price) * sign, 4)
        row.max_adverse = round((p.max_adverse_price - p.avg_entry_price) * sign, 4)
        row.meta = {"signal_key": p.signal_key, **{k: v for k, v in p.meta.items() if k != "features"},
                    "features": p.meta.get("features")}
        s.flush()
        if event == "position_closed" and s.scalar(select(Trade.id).where(Trade.position_id == row.id)) is None:
            r_ps = abs(p.avg_entry_price - p.initial_stop)
            net = p.net_pnl
            s.add(Trade(session_id=self.session_id, position_id=row.id, signal_id=row.signal_id,
                        decision_run_id=p.meta.get("run_id"), symbol=p.symbol, side=p.side, quantity=p.quantity,
                        entry_price=p.avg_entry_price, exit_price=p.avg_exit_price, entry_at=as_db(p.opened_at),
                        exit_at=as_db(p.closed_at), gross_pnl=round(p.realized_pnl, 4), charges=round(p.charges, 4),
                        net_pnl=net, r_multiple=round(net / (r_ps * p.quantity), 3) if r_ps else None,
                        planned_rr=p.meta.get("planned_rr"), exit_reason=p.exit_reason or "EXIT",
                        holding_seconds=(p.closed_at - p.opened_at).total_seconds(),
                        strategy_code=row.strategy_code, strategy_version=row.strategy_version,
                        market_regime=p.meta.get("market_regime"), data_source=self.data_source,
                        config_snapshot_version=row.config_snapshot_version,
                        explanation={"run_id": p.meta.get("run_id"), "signal_key": p.signal_key,
                                     "features": p.meta.get("features")}))
            if p.signal_key:
                sig = s.scalar(select(TradingSignal).where(TradingSignal.signal_key == p.signal_key))
                if sig:
                    sig.status = "EXECUTED"
            if self.on_trade_closed:
                self.on_trade_closed(p)

    def _save_portfolio(self, s) -> None:
        b = self.broker
        if b is None:
            return
        row = s.scalar(select(Portfolio).where(Portfolio.session_id == self.session_id))
        eq = b.equity()
        if row is None:
            row = Portfolio(session_id=self.session_id, initial_capital=b.initial_capital, cash=b.cash, peak_equity=eq)
            s.add(row)
        row.cash, row.blocked = round(b.cash, 4), round(b.blocked, 4)
        row.realized_pnl, row.charges_paid = round(b.realized_gross, 4), round(b.charges_total, 4)
        row.peak_equity = max(row.peak_equity or eq, eq)
        if row.peak_equity > 0:
            row.max_drawdown_pct = max(row.max_drawdown_pct or 0.0, (row.peak_equity - eq) / row.peak_equity * 100)

    # ------------------------------------------------------------------ restore path
    def restore(self, broker: PaperBroker) -> dict:
        """Rebuild broker state for this session from the database."""
        self.broker = broker
        with self.sf() as s:
            pf = s.scalar(select(Portfolio).where(Portfolio.session_id == self.session_id))
            if pf is not None:
                broker.cash, broker.realized_gross, broker.charges_total = pf.cash, pf.realized_pnl, pf.charges_paid
            seq = 0
            pos_rows = s.scalars(select(Position).where(Position.session_id == self.session_id)).all()
            for r in pos_rows:
                seq = max(seq, _num(r.ref))
                if r.status != "OPEN":
                    continue
                meta = dict(r.meta or {})
                p = SimPosition(r.ref, r.symbol, r.side, r.quantity, r.open_quantity, r.avg_entry_price, r.initial_stop,
                                r.stop_loss, r.target_price, from_db(r.opened_at), meta.pop("signal_key", None),
                                realized_pnl=r.realized_pnl, charges=r.charges, last_price=r.last_price,
                                max_favorable_price=r.avg_entry_price + (r.max_favorable or 0) * (1 if r.side == "LONG" else -1),
                                max_adverse_price=r.avg_entry_price + (r.max_adverse or 0) * (1 if r.side == "LONG" else -1),
                                meta=meta, db_id=r.id)
                broker.positions[p.position_id] = p
            ords = s.scalars(select(Order).where(Order.session_id == self.session_id,
                                                 Order.status.in_(["OPEN", "PARTIALLY_FILLED"]))).all()
            for r in ords:
                m = dict(r.meta or {})
                fills = s.scalars(select(Fill).where(Fill.order_id == r.id)).all()
                o = SimOrder(r.client_order_id, r.symbol, OrderSide(r.side), OrderType(r.order_type), r.quantity,
                             OrderPurpose(r.purpose), from_db(r.submitted_at), from_db(r.eligible_at),
                             limit_price=r.limit_price, trigger_price=r.trigger_price, status=OrderStatus(r.status),
                             filled_quantity=r.filled_quantity, avg_fill_price=r.avg_fill_price,
                             position_id=m.get("position_ref"), signal_key=m.get("signal_key"),
                             bracket_stop=m.get("bracket_stop"), bracket_target=m.get("bracket_target"),
                             oco_group=m.get("oco_group"),
                             fills=[FillRecord(from_db(f.ts), f.quantity, f.price, f.charges, f.charges_detail or {}) for f in fills],
                             meta={k: v for k, v in m.items() if k not in ("signal_key", "bracket_stop", "bracket_target",
                                                                           "oco_group", "position_ref")},
                             db_id=r.id)
                o.meta["_persisted_fills"] = len(fills)
                broker.orders[o.client_order_id] = o
            broker.blocked = sum(p.open_quantity * p.avg_entry_price for p in broker.open_positions())
            broker._seq = max(broker._seq, seq)
        return {"open_positions": len(broker.open_positions()), "active_orders": len(broker.active_orders()),
                "cash": broker.cash, "issues": broker.reconcile()}


def _num(ref: str) -> int:
    digits = "".join(ch for ch in ref if ch.isdigit())
    return int(digits) if digits else 0


def _order_dict(o: SimOrder) -> dict:
    return {"client_order_id": o.client_order_id, "symbol": o.symbol, "side": str(o.side), "type": str(o.order_type),
            "purpose": str(o.purpose), "quantity": o.quantity, "filled": o.filled_quantity, "status": str(o.status),
            "avg_fill_price": o.avg_fill_price, "trigger": o.trigger_price, "limit": o.limit_price,
            "reject_reason": o.reject_reason, "position": o.position_id}


def _position_dict(p: SimPosition) -> dict:
    return {"position_id": p.position_id, "symbol": p.symbol, "side": p.side, "quantity": p.open_quantity,
            "entry": p.avg_entry_price, "stop": p.stop_loss, "target": p.target_price, "status": p.status,
            "last_price": p.last_price, "net_pnl": p.net_pnl if p.status == "CLOSED" else None,
            "exit_reason": p.exit_reason, "opened_at": p.opened_at.isoformat(),
            "opened_at_ist": to_ist(p.opened_at).strftime("%H:%M:%S")}
