# Agent Architecture

All agents are deterministic Python functions with Pydantic input/output schemas
(`backend/app/agents/schemas.py`). LangGraph orchestrates them (`backend/app/agents/graph.py`).
An optional LLM can write human-readable summaries; it never changes a field that the
decision engine reads.

## Graph

```
START → dedupe_guard ─(duplicate)→ decision
            │
            ▼
      market_analysis ─(trading_allowed = false)→ aggregate
            │
   ┌────────┼─────────┐
   ▼        ▼         ▼
technical  news   volatility        (parallel, same superstep)
   └────────┼─────────┘
            ▼
        aggregate → risk → decision ─┬─ APPROVE → execute (ExecutionGateway → PaperBroker)
                                     ├─ REJECT  → log_rejection
                                     └─ WAIT    → schedule_wait
                                                     ↓
                                                    END
```

Monitoring runs outside this graph, once per bar and per tick, for open positions only.

## Node wrapper (`agents/runtime.py`)

Every node is wrapped with:

- `asyncio.wait_for` timeout (`AGENT_TIMEOUT_SECONDS`, default 5 s; news 8 s).
- Retry with exponential backoff for exceptions marked retryable (network, timeouts), default 2 retries.
- On final failure: a typed output with `status=FAILED` and the error text. Never an exception that could leave fields unset.
- Audit: each node's output, duration and error is written through an `AuditSink` (DB in paper mode, in-memory in backtests).

## Agent contracts

| Agent | Key outputs | Fails closed when |
|---|---|---|
| Market Analysis | `market_trend`, `market_regime`, `market_strength`, `sector_strength`, `market_confidence`, `trading_allowed`, `rejection_reasons`, `index_source` | Index data missing and no universe proxy, abnormal move, outside entry window |
| Technical Analysis | `stock_symbol`, `signal`, `entry_price`, `stop_loss`, `target_price`, `trend_confirmation`, `momentum_score`, `technical_confidence`, `rejection_reasons` | Fewer bars than warm-up, stale last bar, no 5m confirmation |
| News Intelligence | `items[]` (headline, sentiment, confidence, category, impact, published_at, freshness, source_url), `trading_risk`, `recommendation`, `provider_status` | Provider down → `news_unavailable_policy` |
| Volatility & Liquidity | `volatility_level`, `liquidity_score`, `spread_percentage`, `spread_source`, `execution_risk`, `market_suitable`, `rejection_reasons` | Missing quote in live mode, ATR% outside band, spread too wide, volume spike, sudden move |
| Risk Management | `approved`, `position_size`, `risk_amount`, `entry_price`, `stop_loss`, `target_price`, `reward_risk_ratio` (cost-adjusted), `daily_risk_remaining`, `rejection_reasons` | Any limit breached; any required input missing |
| Final Decision | `decision` (APPROVE/REJECT/WAIT), `checks[]` (name, passed, detail), `confidence` (informational), `reasoning_summary` | Any mandatory check fails |
| Trade Monitoring | `action` (HOLD/EXIT/MODIFY_STOP), `reason`, `new_stop` | n/a (deterministic price logic) |

## Mandatory decision checks

1. `market_suitable` – market agent succeeded and `trading_allowed`.
2. `market_alignment` – signal side not against a strong market trend (configurable).
3. `technical_signal` – technical agent succeeded with LONG/SHORT.
4. `news_risk` – news agent succeeded and `trading_risk != HIGH`, or provider unavailable and policy allows.
5. `liquidity` – volatility agent succeeded and `market_suitable`.
6. `data_fresh` – last bar age within `max_bar_age_seconds`.
7. `risk_approved` – risk agent approved.
8. `reward_risk` – cost-adjusted R:R ≥ configured minimum.
9. `position_limits` – open positions and trades/day under limits (re-checked).
10. `not_duplicate` – signal key not seen before.

WAIT is returned only when every failed check is in the transient set
(`data_fresh`, `liquidity` with reason `SPREAD_WIDE`) and the wait count is below `max_wait_bars`.
Confidence scores are displayed but never consulted by these checks.
