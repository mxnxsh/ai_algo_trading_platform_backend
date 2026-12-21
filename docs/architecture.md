# System Architecture

## Components

```
                ┌──────────────────────── React (Vite, JS) dashboard ───────────────────────┐
                │ REST (React Query)                                     WebSocket /ws     │
                └───────────────┬───────────────────────────────────────────────┬──────────┘
                                │ Nginx (/api, /ws -> backend, / -> static)     │
┌───────────────────────────────▼───────────────────────────────────────────────▼──────────┐
│ FastAPI app (backend/app)                                                                │
│                                                                                          │
│  api/  websocket/  ── read models, admin-token-protected mutations                       │
│                                                                                          │
│  paper_trading/engine.py  (TradingEngine, asyncio)                                       │
│     │  MarketEvent stream                                                                │
│     ├─ market_data/  providers: Dhan | CSV replay | MOCK  → CandleAggregator → candles   │
│     ├─ indicators/ + scanner/  → per-symbol snapshots                                    │
│     ├─ strategies/  → candidate signals                                                  │
│     ├─ agents/graph.py (LangGraph) → TradeDecision (APPROVE/REJECT/WAIT)                 │
│     │      agents never hold a broker reference                                          │
│     ├─ execution/gateway.py  re-checks risk approval → PaperBroker                       │
│     ├─ agents/monitoring_agent.py (deterministic exits)                                  │
│     └─ portfolio/, analytics/                                                            │
│                                                                                          │
│  news/  NewsService (NSE RSS, Marketaux, MOCK) → sentiment → classification → DB         │
│  backtesting/  same strategy, agents, risk and fill model, simulated clock               │
│  validation/  readiness checks, 60-day program, reports                                  │
└───────────┬──────────────────────────────────────┬───────────────────────────────────────┘
            │ SQLAlchemy 2                          │ redis-py (optional; degrades to in-process)
        MySQL 8                                   Redis (pub/sub fan-out, dedupe keys, latest quotes)
```

## Key design decisions

| Decision | Choice | Reason |
|---|---|---|
| Indicator library | Own pandas/NumPy implementations | TA-Lib needs a C build on Windows; pandas-ta is unmaintained against NumPy 2. Our versions are unit-tested against hand-computed values. |
| One engine for paper and backtest | Shared strategy, agents, risk engine, fill model | Results stay comparable; only the clock and data source differ. |
| Agent execution | LangGraph `StateGraph`, async nodes, per-node timeout and retry wrapper | A timed-out or crashed node produces a `FAILED` output that the decision engine treats as a rejection. |
| Checkpointing | `AsyncSqliteSaver` file under `data/checkpoints/`; DB audit tables are the primary record | No official MySQL checkpointer exists. |
| Idempotency | `signal_key = symbol|strategy_version|bar_ts|side`, unique in `trading_signals`; `client_order_id` unique in `orders` | Duplicate signals and duplicate orders are rejected at the DB level. |
| Live trading | `LiveBrokerDisabled` raises on every call; settings validator refuses `LIVE_TRADING_ENABLED=true` | Requirement NFR-01. |
| Time | UTC in DB, IST in logic, `Clock` abstraction (real or simulated) | Replay and backtests run without wall-clock coupling. |
| Redis | Optional | If Redis is down the app falls back to in-process pub/sub and reports `redis: degraded` in `/api/health`. Trading does not depend on Redis. |

## Data flow per completed 1-minute bar

1. Aggregator finalises bars, validates (OHLC sanity, duplicates, gaps), persists `market_candles`.
2. Indicators recomputed for the symbol window; scanner snapshot broadcast.
3. Monitoring agent evaluates open positions (stop, target, trailing, time stop, opposite signal, EOD).
4. Strategy evaluates the latest completed bar. Candidate signal → `signal_key` dedupe.
5. LangGraph run: market → (technical ∥ news ∥ volatility) → aggregate → risk → decision → route.
6. APPROVE → `ExecutionGateway` → `PaperBroker.submit()`; REJECT → logged; WAIT → re-evaluated on next bar (max N waits).
7. Everything persisted: `agent_runs`, `agent_decisions`, `trading_signals`, `orders`, `trades`, `positions`, `risk_events`, `execution_logs`.

## Module map

See the README's project tree. Each module has a single responsibility and no module under
`agents/` imports from `execution/`.

## Configuration management (v0.2)

All runtime settings are stored in MySQL and managed from the dashboard through a single
`ConfigService` (validation → hard limits → dependency checks → confirmation → version → audit).
Sessions run on immutable configuration snapshots; see [configuration.md](configuration.md).

## Repositories

- `ai_algo_trading_platform_backend`: backend, infrastructure, docs, scripts (this repository).
- `ai_algo_trading_platform_frontend`: React dashboard and the Chrome end-to-end test, cloned into `./frontend`.
