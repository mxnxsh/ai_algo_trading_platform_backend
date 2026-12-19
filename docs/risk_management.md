# Risk Management

## Controls

| Control | Default | Where enforced |
|---|---|---|
| Execution mode | PAPER only | `Settings` validator (startup fails if `LIVE_TRADING_ENABLED=true`), `LiveBrokerDisabled`, entrypoint script, no live order code |
| Risk per trade | 0.25% of min(virtual capital, start-of-day equity), **including estimated stop-out charges** | `RiskEngine` |
| Daily loss limit | 1% realised net; each new trade's worst case must fit in the remaining budget (minus open risk) | `RiskEngine` |
| Max open positions | 2 (pending entries count) | `RiskEngine`, `DailyRiskTracker` |
| Max trades/day | 8 entries | `RiskEngine` |
| Consecutive losses | 2 → no new entries for the rest of the day | `RiskEngine` |
| Min reward/risk | 2.0 **net of charges** | `RiskEngine`, decision check |
| Leverage | none: notional ≤ available cash (shorts block the same notional) | `RiskEngine`, `PaperBroker` |
| Liquidity | quantity ≤ 5% of average 1m volume | `RiskEngine` |
| Overnight | disabled: monitoring exits from 15:15, forced close at day end | monitoring agent, engine |
| Duplicates | `trading_signals.signal_key` unique, `orders.client_order_id` unique, Redis SETNX fast path | DB, gateway, broker |
| Stale data | bar age ≤ 90 s, quote age ≤ 10 s, missing quote in live paper = reject | decision + volatility agent |
| Kill switch | blocks entries, flattens positions, engine → HALTED; release returns to PAUSED | engine, broker |
| Re-check | ExecutionGateway re-runs the risk engine on fresh state just before submitting | gateway |

All calculations are deterministic Python. No LLM is involved in sizing, stops, targets or exits.
Every limit hit is written to `risk_events`.

## Fail-safe behaviour

| Failure | Behaviour |
|---|---|
| Agent exception / timeout | typed FAILED/TIMEOUT output → its check fails → REJECT |
| Decision engine exception | REJECT |
| Graph crash | run marked FAILED, nothing executed |
| News provider down | `news_unavailable_policy` (default reject); known high-impact events still block |
| Redis down | in-memory fallback; trading unaffected; `/api/health` shows degraded |
| Database down | health shows degraded; broker listener errors are logged and do not corrupt broker state |
| Restart | sessions marked INTERRUPTED; resume restores orders/positions/cash from DB; in-flight agent runs are ABANDONED (their bar is no longer fresh) |
| Unknown holiday calendar year | engine refuses to trade on those dates |

## Regulatory notes (India) {#regulatory}

This is a summary for orientation, not legal advice. Verify against the primary sources before any
live use.

- **SEBI retail algo framework** – circular SEBI/HO/MIRSD/MIRSD-PoD/P/CIR/2025/0000013 (4 Feb 2025),
  "Safer participation of retail investors in Algorithmic trading", with implementation timelines
  extended by later circulars; widely reported as fully applicable to brokers from 1 April 2026.
  Key points as reported: every API order is treated as an algo order and must carry an
  exchange-issued Algo ID; API access needs static IP whitelisting and two-factor authentication;
  orders above the exchange's orders-per-second threshold require strategy registration; third-party
  algo providers must be empanelled with exchanges; the broker is responsible for algo orders.
  Sources: [SEBI circular PDF (Sep 2025 update)](https://www.sebi.gov.in/sebi_data/attachdocs/sep-2025/1759232056254.pdf),
  [QuantInsti summary](https://www.quantinsti.com/articles/algorithmic-trading-india/),
  [Tradetron summary](https://tradetron.tech/pages/sebi-algo-trading-rules). Content was rephrased for compliance with licensing restrictions.
- **Broker API** – Dhan provides trading and data APIs; order placement would need Algo-ID tagging,
  static IP and the broker's approval process. None of this is implemented, by design.
- **Market data licensing** – real-time NSE data is licensed. Use the broker's data API under its
  terms or a licensed vendor. Do not redistribute exchange data. The NSE RSS feeds used for corporate
  announcements are public feeds; respect NSE's website terms and rate-limit polling.
- **Charges** – STT, stamp duty, exchange, SEBI and GST rates change by notification; the schedule in
  `app/risk/charges.py` is dated and the pre-Oct-2024 row is marked unverified.
- **Short selling** – retail intraday shorts in cash equity must be squared off the same day; broker
  MIS eligibility varies by stock.

The platform does not claim regulatory compliance.
