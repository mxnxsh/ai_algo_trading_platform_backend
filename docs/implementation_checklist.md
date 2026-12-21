# Implementation Checklist

Legend: [x] done and tested here, [~] implemented but not verifiable in this environment, [ ] not done.

## Phase 1 – Foundation
- [x] Settings with paper-only enforcement (startup refuses live mode)
- [x] IST clock, simulated clock, NSE calendar (2026 official list, strict on unknown years)
- [x] SQLAlchemy models for all 22 required tables (+ fills, trading_configs, validation_programs)
- [x] Alembic initial migration; `alembic check` clean on SQLite; MySQL DDL generated offline
- [~] Migration applied on a live MySQL 8 server (CI job provided; no MySQL here)
- [x] Redis KV with in-memory fallback, event bus
- [x] FastAPI app, health, admin-token auth

## Phase 2 – Market data and scanner
- [x] Provider interfaces (MarketData, Historical, BrokerData, BrokerExecution, News)
- [x] MOCK provider (labelled), CSV import/replay, data cleaning (no gap filling)
- [~] Dhan REST + WebSocket adapter: packet parsing and reconnect logic unit-tested; not run against Dhan
- [x] Tick → 1m aggregation, 5m resampling with availability times, stale/duplicate/late handling
- [x] Scanner

## Phase 3 – Quant engine
- [x] Indicators, candle patterns, support/resistance (causality tested)
- [x] VWAP pullback strategy, ORB (experimental, disabled; single-enabled rule)
- [x] Date-versioned Indian charges, sizing, risk engine

## Phase 4 – LangGraph agents
- [x] Pydantic schemas, typed state, seven agents
- [x] Parallel fan-out/join, timeouts, retries, fail-closed outputs, audit, dedupe, WAIT routing
- [x] Checkpoint resume (InMemorySaver in tests; AsyncSqliteSaver in the engine)

## Phase 5 – News intelligence
- [x] NSE RSS (defusedxml), Marketaux, MOCK providers; publication vs ingestion time
- [x] Dedupe, symbol mapping, lexicon sentiment, classification, impact, market-wide macro items
- [~] FinBERT path (needs `requirements-ml.txt`; not installed here)
- [~] LLM summaries via OpenAI/Ollama structured output (no key/model here)

## Phase 6 – Backtesting
- [x] Event-driven engine on production components, costs, slippage, spread, partial fills, EOD
- [x] 60/20/20 split, walk-forward, variants A–D, metrics with CIs, counterfactuals
- [x] Research-only XGBoost model
- [ ] Backtest on genuine market data (no data available here)

## Phase 7 – Paper broker and engine
- [x] PaperBroker with all order types and conservative fills, reconciliation
- [x] ExecutionGateway with risk re-check; LiveBrokerDisabled
- [x] Engine start/stop/pause/resume, kill switch, EOD square-off, persistence, restart recovery

## Phase 8 – React dashboard
- [x] 14 navigation sections, WebSocket updates, admin token, confirmations, CSV export, JavaScript only

## Phase 9 – 60-day validation
- [x] Readiness checks, program lifecycle, daily/milestone/final reports, agent analytics
- [ ] Actual 60-day run (requires Dhan credentials and calendar time)

## Phase 11 – Dynamic control center and configuration management
- [x] Config tables (system, trading modes, risk, AI providers/models, agents, strategies, market data/news providers, universe) + versions + audit log; migration 0002
- [x] ConfigService pipeline: schema validation, hard limits, dependency checks, confirmation for high-impact changes, optimistic concurrency, rollback, audit of rejected attempts
- [x] Roles (admin / operator / viewer); credentials encrypted (Fernet), never returned
- [x] Runtime config resolved from MySQL and frozen per session; snapshot version on signals, agent runs, positions, trades; explicit safe transition while paused
- [x] Trading Mode Control Center: paper controls, settings, portfolio reset, history; live activation request evaluated, logged, always denied
- [x] AI model router: default/fallback, timeouts, retries, connectivity test, usage/latency/token/error log
- [x] Agent management with mandatory/required-agent rules; disabled optional agents shown as skipped checks; confidence thresholds only tighten
- [x] Strategy management: three types (VWAP pullback, ORB, EMA trend), configurable periods/conditions/stops/targets/window, instances from templates, one active
- [x] Providers: Dhan, CSV replay, mock, synthetic; NSE, BSE, Marketaux, licensed RSS, mock news; roles, tests, Dhan instrument sync
- [x] Trading universe: Nifty 50 / Next 50 from official lists, custom lists, filters, eligibility validation enforced at session start
- [x] System settings: calendar per confirmed year, session, freshness, WebSocket, logging, agent execution, webhook notifications, health
- [~] Provider and model connectivity against real Dhan / OpenAI / Ollama (no credentials here; tested with mocked HTTP)

## Phase 10 – Testing, deployment, docs
- [x] Backend pytest suite, frontend Vitest suite, Chrome end-to-end script (`frontend/e2e`), production frontend build
- [x] Dockerfiles, compose (config validated), nginx, GitHub Actions
- [~] Docker images built and stack started (Docker daemon not running here)
- [x] Documentation set
