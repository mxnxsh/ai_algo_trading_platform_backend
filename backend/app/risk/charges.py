"""Indian intraday (MIS) cash-equity charges on NSE, versioned by trade date.

Rates (percent of turnover unless noted). Sources checked 2026-12-19: Dhan, Groww, Rupeezy,
HDFC Sky public charge pages. Verify against your broker's contract notes before relying on them.

  STT                 0.025% sell side (intraday equity)
  NSE transaction     0.00297% both sides (from 2024-10-01; 0.00322% before, unverified)
  SEBI turnover fee   Rs 10 per crore = 0.0001% both sides
  NSE IPFT            Rs 10 per crore = 0.0001% both sides (some brokers fold this into txn charges)
  Stamp duty          0.003% buy side (intraday, uniform since 2020-07-01)
  GST                 18% on (brokerage + transaction charges + SEBI fee + IPFT)
  Brokerage           broker specific; default min(Rs 20, 0.03%) per executed order
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date


@dataclass(frozen=True)
class ChargeSchedule:
    effective_from: date
    effective_to: date | None
    stt_sell_pct: float
    exchange_txn_pct: float
    sebi_fee_pct: float
    ipft_pct: float
    stamp_buy_pct: float
    gst_pct: float
    verified: bool
    source: str


SCHEDULES: list[ChargeSchedule] = [
    ChargeSchedule(date(2023, 1, 1), date(2024, 9, 30), 0.025, 0.00322, 0.0001, 0.0001, 0.003, 18.0, False,
                   "Pre-Oct-2024 NSE rate as widely reported; not verified against an NSE circular"),
    ChargeSchedule(date(2024, 10, 1), None, 0.025, 0.00297, 0.0001, 0.0001, 0.003, 18.0, True,
                   "NSE uniform rate effective 2024-10-01; broker charge pages (Groww, Rupeezy, Dhan)"),
]


class ChargeScheduleMissing(LookupError):
    pass


def schedule_for(d: date) -> ChargeSchedule:
    for s in SCHEDULES:
        if s.effective_from <= d and (s.effective_to is None or d <= s.effective_to):
            return s
    raise ChargeScheduleMissing(f"no charge schedule covers {d}; add one to app/risk/charges.py")


@dataclass
class ChargeBreakdown:
    brokerage: float = 0.0
    stt: float = 0.0
    exchange_txn: float = 0.0
    sebi_fee: float = 0.0
    ipft: float = 0.0
    stamp_duty: float = 0.0
    gst: float = 0.0
    schedule_verified: bool = True

    @property
    def total(self) -> float:
        return round(self.brokerage + self.stt + self.exchange_txn + self.sebi_fee + self.ipft + self.stamp_duty
                     + self.gst, 4)

    def __add__(self, o: "ChargeBreakdown") -> "ChargeBreakdown":
        return ChargeBreakdown(self.brokerage + o.brokerage, self.stt + o.stt, self.exchange_txn + o.exchange_txn,
                               self.sebi_fee + o.sebi_fee, self.ipft + o.ipft, self.stamp_duty + o.stamp_duty,
                               self.gst + o.gst, self.schedule_verified and o.schedule_verified)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["total"] = self.total
        return d


@dataclass(frozen=True)
class BrokerageModel:
    model: str = "flat_or_pct"  # flat_or_pct | zero
    flat_per_order: float = 20.0
    pct: float = 0.03

    def brokerage(self, turnover: float) -> float:
        if self.model == "zero":
            return 0.0
        return min(self.flat_per_order, turnover * self.pct / 100)


def leg_charges(side: str, price: float, qty: int, trade_date: date,
                brokerage: BrokerageModel = BrokerageModel()) -> ChargeBreakdown:
    """Charges for one executed order leg. side = BUY | SELL."""
    s = schedule_for(trade_date)
    turnover = price * qty
    b = brokerage.brokerage(turnover)
    txn = turnover * s.exchange_txn_pct / 100
    sebi = turnover * s.sebi_fee_pct / 100
    ipft = turnover * s.ipft_pct / 100
    stt = turnover * s.stt_sell_pct / 100 if side == "SELL" else 0.0
    stamp = turnover * s.stamp_buy_pct / 100 if side == "BUY" else 0.0
    gst = (b + txn + sebi + ipft) * s.gst_pct / 100
    r = lambda x: round(x, 4)  # noqa: E731
    return ChargeBreakdown(r(b), r(stt), r(txn), r(sebi), r(ipft), r(stamp), r(gst), s.verified)


def round_trip_charges(side: str, entry: float, exit_: float, qty: int, trade_date: date,
                       brokerage: BrokerageModel = BrokerageModel()) -> ChargeBreakdown:
    """side = LONG (buy then sell) or SHORT (sell then buy)."""
    if side == "LONG":
        return leg_charges("BUY", entry, qty, trade_date, brokerage) + leg_charges("SELL", exit_, qty, trade_date, brokerage)
    return leg_charges("SELL", entry, qty, trade_date, brokerage) + leg_charges("BUY", exit_, qty, trade_date, brokerage)
