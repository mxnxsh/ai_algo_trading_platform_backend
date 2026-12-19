from datetime import date, datetime

import pytest

from app.core.clock import IST
from app.core.trading_config import ExecutionModel, RiskLimits, SessionConfig
from app.risk.charges import BrokerageModel, ChargeScheduleMissing, leg_charges, round_trip_charges
from app.risk.engine import AccountState, RiskEngine, TradeProposal

D = date(2026, 12, 18)
T = datetime(2026, 12, 18, 10, 30, tzinfo=IST)


def test_leg_charges_buy_and_sell():
    buy = leg_charges("BUY", 1000, 50, D)           # turnover 50,000
    assert buy.brokerage == pytest.approx(15.0)       # min(20, 0.03% = 15)
    assert buy.stt == 0
    assert buy.stamp_duty == pytest.approx(1.5)
    assert buy.exchange_txn == pytest.approx(1.485)
    sell = leg_charges("SELL", 1000, 50, D)
    assert sell.stt == pytest.approx(12.5)
    assert sell.stamp_duty == 0
    assert sell.gst == pytest.approx(0.18 * (15 + 1.485 + 0.05 + 0.05), rel=1e-6)


def test_zero_brokerage_and_flat_cap():
    assert leg_charges("BUY", 1000, 500, D).brokerage == 20.0  # capped at Rs 20
    assert leg_charges("BUY", 1000, 50, D, BrokerageModel("zero")).brokerage == 0.0


def test_charge_schedule_by_date():
    old = leg_charges("BUY", 1000, 100, date(2024, 6, 3))
    new = leg_charges("BUY", 1000, 100, date(2024, 10, 3))
    assert old.exchange_txn > new.exchange_txn
    assert not old.schedule_verified and new.schedule_verified
    with pytest.raises(ChargeScheduleMissing):
        leg_charges("BUY", 1000, 1, date(2019, 1, 1))


def test_round_trip_short_has_stt_on_entry():
    rt = round_trip_charges("SHORT", 1000, 990, 10, D)
    assert rt.stt == pytest.approx(1000 * 10 * 0.00025)


def engine(**over):
    return RiskEngine(RiskLimits(**over), SessionConfig(), ExecutionModel())


def proposal(**over):
    p = dict(symbol="RELIANCE", side="LONG", entry_price=1000.0, stop_loss=995.0, target_price=1015.0,
             signal_key="k1", decision_time=T, avg_volume_1m=100_000)
    p.update(over)
    return TradeProposal(**p)


def account(**over):
    a = dict(equity_start_of_day=100_000, available_cash=100_000)
    a.update(over)
    return AccountState(**a)


def test_brief_sizing_example_and_costs_inside_risk():
    r = engine().evaluate(proposal(), account())
    assert r.approved, r.rejection_reasons
    assert r.max_risk_per_trade == 250.0
    # 250 / 5 = 50 shares before costs; costs at stop push it below 50
    assert 40 <= r.position_size < 50
    assert r.risk_amount <= 250.0
    assert r.reward_risk_ratio >= 2.0


def test_reject_rr_below_min_after_costs():
    r = engine().evaluate(proposal(target_price=1010.0), account())  # gross 2:1, net < 2
    assert not r.approved
    assert "REWARD_RISK_BELOW_MIN_AFTER_COSTS" in r.rejection_reasons


@pytest.mark.parametrize("acct,code", [
    ({"kill_switch": True}, "KILL_SWITCH_ACTIVE"),
    ({"open_positions": ["A", "B"]}, "MAX_OPEN_POSITIONS"),
    ({"open_positions": ["RELIANCE"]}, "POSITION_ALREADY_OPEN_IN_SYMBOL"),
    ({"trades_today": 8}, "MAX_TRADES_PER_DAY"),
    ({"consecutive_losses": 2}, "CONSECUTIVE_LOSS_PAUSE"),
    ({"realized_pnl_today": -1000.0}, "DAILY_LOSS_LIMIT_REACHED"),
    ({"seen_signal_keys": {"k1"}}, "DUPLICATE_SIGNAL"),
])
def test_hard_limits(acct, code):
    r = engine().evaluate(proposal(), account(**acct))
    assert not r.approved and code in r.rejection_reasons and r.position_size == 0


def test_daily_risk_remaining_shrinks_size():
    r = engine().evaluate(proposal(), account(realized_pnl_today=-850.0))  # 150 left of 1000
    assert r.approved and r.risk_amount <= 150.0


def test_daily_budget_exhausted():
    r = engine().evaluate(proposal(), account(realized_pnl_today=-990.0))
    assert not r.approved and "DAILY_RISK_BUDGET_EXHAUSTED" in r.rejection_reasons


def test_no_leverage_cash_cap():
    r = engine().evaluate(proposal(entry_price=1000, stop_loss=999.5, target_price=1010), account(available_cash=20_000))
    assert r.position_size * 1000 <= 20_000


def test_insufficient_capital():
    r = engine().evaluate(proposal(), account(available_cash=500))
    assert not r.approved and "INSUFFICIENT_CAPITAL" in r.rejection_reasons


def test_liquidity_cap():
    r = engine().evaluate(proposal(avg_volume_1m=200), account())  # 5% of 200 = 10 shares
    assert r.position_size <= 10


def test_invalid_levels_and_short_rules():
    r = engine().evaluate(proposal(stop_loss=1001), account())
    assert "INVALID_STOP_TARGET_LEVELS" in r.rejection_reasons
    r = engine().evaluate(proposal(side="SHORT", stop_loss=1005, target_price=985, shortable=False), account())
    assert "SHORT_NOT_ALLOWED" in r.rejection_reasons
    r = engine().evaluate(proposal(side="SHORT", stop_loss=1005, target_price=985), account())
    assert r.approved


def test_entry_window():
    late = datetime(2026, 12, 18, 15, 0, tzinfo=IST)
    r = engine().evaluate(proposal(decision_time=late), account())
    assert "OUTSIDE_ENTRY_WINDOW" in r.rejection_reasons


def test_reduced_size_factor():
    full = engine().evaluate(proposal(), account())
    half = engine().evaluate(proposal(size_factor=0.5), account())
    assert half.position_size < full.position_size and half.max_risk_per_trade == 125.0
