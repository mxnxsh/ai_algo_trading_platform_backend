from datetime import UTC, datetime, timedelta

import pytest

from app.core.clock import SimulatedClock
from app.core.config import LiveTradingNotSupportedError
from app.core.trading_config import ExecutionModel
from app.execution.interfaces import OrderPurpose, OrderSide, OrderStatus, OrderType, SimOrder
from app.execution.live_guard import LiveBrokerDisabled
from app.execution.paper_broker import DuplicateOrderError, PaperBroker

T0 = datetime(2026, 12, 18, 4, 30, tzinfo=UTC)  # 10:00 IST


def broker(**ex):
    params = dict(slippage_bps=0, assumed_spread_bps=0, latency_ms=250, max_volume_participation_pct=10)
    params.update(ex)
    clock = SimulatedClock(T0)
    events = []
    b = PaperBroker(100_000, ExecutionModel(**params), clock, listener=lambda e, o: events.append(e))
    return b, clock, events


def bar(b, start, o, h, low, c, v=100_000, sym="X"):
    b.clock.set(start + timedelta(minutes=1))
    b.on_bar(sym, start, o, h, low, c, v)


def enter(b, side="LONG", qty=50, ref=1000.0, stop=995.0, target=1010.0, coid="e1"):
    return b.submit_entry(client_order_id=coid, symbol="X", side=side, quantity=qty, ref_price=ref, stop=stop,
                          target=target, signal_key=coid)


def test_market_entry_fills_next_bar_open_and_places_bracket():
    b, clock, ev = broker(slippage_bps=10)
    o = enter(b)
    assert o.status == OrderStatus.OPEN
    bar(b, T0, 1000, 1001, 999, 1000.5)
    assert o.status == OrderStatus.FILLED and o.avg_fill_price == pytest.approx(1001.0)  # +10bps, tick up
    pos = b.open_positions()[0]
    assert pos.stop_loss == pytest.approx(996.0) and pos.target_price == pytest.approx(1011.0)  # re-anchored
    kinds = {x.purpose for x in b.active_orders()}
    assert kinds == {OrderPurpose.STOP, OrderPurpose.TARGET}
    assert "position_opened" in ev
    assert b.reconcile() == []


def test_limit_touch_is_not_a_fill_but_trade_through_is():
    b, clock, _ = broker()
    enter(b)
    bar(b, T0, 1000, 1000, 1000, 1000)
    t1 = T0 + timedelta(minutes=1)
    bar(b, t1, 1005, 1010, 1004, 1008)   # touches target 1010 exactly
    assert b.open_positions(), "touch must not fill a limit order"
    bar(b, t1 + timedelta(minutes=1), 1008, 1010.05, 1007, 1009)  # trades through by a tick
    assert not b.open_positions()
    p = list(b.positions.values())[0]
    assert p.exit_reason == "TARGET" and p.avg_exit_price == 1010.0


def test_stop_first_when_bar_hits_both():
    b, clock, _ = broker()
    enter(b)
    bar(b, T0, 1000, 1000, 1000, 1000)
    bar(b, T0 + timedelta(minutes=1), 1000, 1020, 990, 1015)
    p = list(b.positions.values())[0]
    assert p.exit_reason == "STOP_LOSS" and p.avg_exit_price == 995.0
    assert not b.active_orders()  # OCO target cancelled


def test_stop_gap_fills_at_open():
    b, clock, _ = broker()
    enter(b)
    bar(b, T0, 1000, 1000, 1000, 1000)
    bar(b, T0 + timedelta(minutes=1), 990, 992, 985, 991)
    assert list(b.positions.values())[0].avg_exit_price == 990.0


def test_partial_fills_by_volume_and_entry_timeout():
    b, clock, ev = broker()
    o = enter(b, qty=50)
    bar(b, T0, 1000, 1000.5, 999.5, 1000, v=300)    # cap 30
    assert o.status == OrderStatus.PARTIALLY_FILLED and o.filled_quantity == 30
    pos = b.open_positions()[0]
    stop = [x for x in b.active_orders() if x.purpose == OrderPurpose.STOP][0]
    assert stop.quantity == 30
    bar(b, T0 + timedelta(minutes=1), 1000, 1000.5, 999.5, 1000, v=100)  # 10 more
    assert o.filled_quantity == 40 and pos.open_quantity == 40 and stop.quantity == 40
    bar(b, T0 + timedelta(minutes=2), 1000, 1000.5, 999.5, 1000, v=0)
    assert o.status == OrderStatus.CANCELLED and o.meta["cancel_reason"] == "ENTRY_TIMEOUT_REMAINDER"
    assert "order_partially_filled" in ev and b.reconcile() == []


def test_partial_stop_fill_keeps_remaining_protected():
    b, clock, _ = broker()
    enter(b, qty=50)
    bar(b, T0, 1000, 1000, 1000, 1000)
    bar(b, T0 + timedelta(minutes=1), 999, 999, 990, 991, v=200)  # only 20 can fill
    pos = b.open_positions()[0]
    assert pos.open_quantity == 30
    tgt = [x for x in b.active_orders() if x.purpose == OrderPurpose.TARGET][0]
    assert tgt.remaining == 30
    bar(b, T0 + timedelta(minutes=2), 991, 991, 989, 990, v=100_000)
    assert not b.open_positions()


def test_rejections():
    b, clock, ev = broker()
    assert enter(b, qty=0, coid="a").reject_reason == "INVALID_QUANTITY"
    assert enter(b, qty=200, coid="b").reject_reason == "INSUFFICIENT_FUNDS"
    b.kill_switch = True
    assert enter(b, coid="c").reject_reason == "KILL_SWITCH_ACTIVE"
    b.kill_switch = False
    closed = PaperBroker(100_000, ExecutionModel(), clock, is_market_open=lambda t: False)
    o = closed.submit_entry(client_order_id="d", symbol="X", side="LONG", quantity=1, ref_price=100, stop=99, target=102)
    assert o.reject_reason == "MARKET_CLOSED"
    x = SimOrder("x1", "X", OrderSide.SELL, OrderType.MARKET, 10, OrderPurpose.EXIT, T0, T0, position_id="nope")
    assert b.submit_order(x).reject_reason == "NO_OPEN_POSITION"
    assert "order_rejected" in ev


def test_duplicate_client_order_id():
    b, *_ = broker()
    enter(b, coid="dup")
    with pytest.raises(DuplicateOrderError):
        enter(b, coid="dup")


def test_cancel_and_modify():
    b, *_ = broker()
    o = enter(b)
    b.modify_order(o.client_order_id, quantity=40)
    assert o.quantity == 40
    b.cancel_order(o.client_order_id, "user")
    assert o.status == OrderStatus.CANCELLED
    with pytest.raises(ValueError):
        b.modify_order(o.client_order_id, quantity=10)


def test_short_position_and_cash_accounting():
    b, *_ = broker()
    enter(b, side="SHORT", stop=1005, target=990)
    bar(b, T0, 1000, 1000, 1000, 1000)
    pos = b.open_positions()[0]
    assert pos.side == "SHORT" and b.blocked == pytest.approx(50 * 1000)
    bar(b, T0 + timedelta(minutes=1), 995, 996, 989, 990)  # trades through 990 by a tick
    p = list(b.positions.values())[0]
    assert p.exit_reason == "TARGET" and p.realized_pnl == pytest.approx(500)
    assert b.cash == pytest.approx(100_000 + 500 - b.charges_total)
    assert b.blocked == 0 and b.reconcile() == []


def test_manual_exit_and_trailing_stop_modification():
    b, *_ = broker()
    enter(b)
    bar(b, T0, 1000, 1000, 1000, 1000)
    pos = b.open_positions()[0]
    assert b.modify_stop(pos.position_id, 1001.0)
    bar(b, T0 + timedelta(minutes=1), 1003, 1004, 1000, 1002)
    p = list(b.positions.values())[0]
    assert p.exit_reason == "TRAILING_STOP"
    b2, *_ = broker()
    enter(b2)
    bar(b2, T0, 1000, 1000, 1000, 1000)
    b2.exit_position(b2.open_positions()[0].position_id, "EOD_SQUARE_OFF")
    bar(b2, T0 + timedelta(minutes=1), 1002, 1003, 1001, 1002)
    assert list(b2.positions.values())[0].exit_reason == "EOD_SQUARE_OFF"


def test_tick_mode_fills_at_quote():
    b, clock, _ = broker(slippage_bps=0)
    enter(b)
    clock.set(T0 + timedelta(seconds=1))
    b.on_tick("X", clock.now(), 1000, bid=999.9, ask=1000.1, ask_qty=20)
    o = b.orders["e1"]
    assert o.filled_quantity == 20 and o.avg_fill_price == 1000.1      # partial at ask size
    b.on_tick("X", clock.now() + timedelta(seconds=1), 1000, bid=999.9, ask=1000.1, ask_qty=1000)
    assert o.status == OrderStatus.FILLED
    pos = b.open_positions()[0]
    b.on_tick("X", clock.now() + timedelta(seconds=2), pos.stop_loss - 0.05, bid=pos.stop_loss - 0.1, ask=pos.stop_loss)
    assert not b.open_positions()


def test_latency_prevents_same_instant_fill():
    b, clock, _ = broker(latency_ms=2000)
    enter(b)
    b.on_tick("X", T0 + timedelta(milliseconds=500), 1000, 999.9, 1000.1)
    assert b.orders["e1"].filled_quantity == 0


def test_live_broker_is_disabled():
    with pytest.raises(LiveTradingNotSupportedError):
        LiveBrokerDisabled().submit_order(None)
