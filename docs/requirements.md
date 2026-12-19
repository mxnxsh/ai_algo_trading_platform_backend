# Requirements Specification

Status: living document. Last updated at project start (2026-12-19).

## 1. Purpose

A research and **paper-trading-only** platform that tests whether a multi-agent decision
pipeline adds a repeatable, cost-adjusted edge to an NSE cash-equity scalping strategy.

The research targets below are hypotheses to test. They are not acceptance criteria for the
software, and results must never be tuned or filtered to reach them.

| Metric | Research target |
|---|---|
| Win rate | 70% |
| Planned reward/risk | >= 2:1 after estimated costs |
| Net expectancy | > 0 after all charges |
| Profit factor | > 1.5 |
| Max drawdown | <= 10% |

## 2. Functional requirements

| ID | Requirement |
|---|---|
| FR-01 | Ingest 1-minute data from a pluggable provider: Dhan (credentials), CSV import, or a clearly-labelled MOCK generator. |
| FR-02 | Aggregate ticks into 1-minute candles, resample to 5-minute, detect missing/duplicate/stale bars. |
| FR-03 | Compute EMA9, EMA21, VWAP (session reset), RSI14, ATR14, Volume SMA20, relative volume, candle patterns, support/resistance. |
| FR-04 | Scanner publishes per-symbol indicator snapshots and current signal. |
| FR-05 | VWAP Pullback strategy (enabled). Opening Range Breakout (experimental, disabled by default). |
| FR-06 | Seven agents (market, technical, news, volatility, risk, decision, monitoring) with Pydantic structured outputs, orchestrated by LangGraph. |
| FR-07 | The decision engine uses deterministic hard rules. A failed, timed-out or missing agent output is a rejection. |
| FR-08 | Risk engine: 0.25% risk/trade, 1% daily loss limit, 2 open positions, 8 trades/day, pause after 2 consecutive losses, 2:1 min cost-adjusted R:R, no leverage, no overnight positions. |
| FR-09 | PaperBroker: market, limit and stop orders, cancel, modify, partial fills, rejections, latency, slippage, spread, statutory charges, restart recovery, EOD square-off. |
| FR-10 | News service: ingest, dedupe, map to symbols, sentiment (FinBERT if installed, lexicon fallback otherwise), event classification, impact score, freshness from publication time. |
| FR-11 | Backtester: multi-symbol, 1m execution with 5m confirmation, no look-ahead, Indian charges by trade date, 60/20/20 chronological split, walk-forward, comparative variants A-D. |
| FR-12 | 60-day validation program: readiness gate, calendar vs trading-session day counts, daily reports, agent analytics, milestones, final readiness report. Live trading stays disabled. |
| FR-13 | React (JavaScript only) dashboard with the pages listed in the brief, live updates over WebSocket. |
| FR-14 | All trading/risk/strategy configuration editable from the dashboard, stored in the database with version history. |
| FR-15 | Full audit trail: every agent output for every opportunity persisted and queryable. |

## 3. Non-functional requirements

| ID | Requirement |
|---|---|
| NFR-01 | Paper only. No functional live order path. Backend refuses to start with `LIVE_TRADING_ENABLED=true`. |
| NFR-02 | Core trading works with no LLM. LLM is optional (OpenAI or Ollama) and only writes summaries. |
| NFR-03 | All financial calculations are deterministic Python. |
| NFR-04 | Secrets come from environment variables only. Broker credentials never reach the frontend. |
| NFR-05 | Mutating API endpoints require an admin token. |
| NFR-06 | Timestamps stored in UTC; trading logic runs in Asia/Kolkata. |
| NFR-07 | Mock or simulated data is labelled at every layer (API payloads, DB rows, UI badges) and is excluded from the 60-day validation. |
| NFR-08 | Restart-safe: open orders, positions, sessions and pending agent runs recover from the database. |

## 4. Fail-safe policies

- Missing market data, stale quotes, or missing spread in live paper mode: reject.
- News provider unavailable: configurable `news_unavailable_policy` (default `reject`).
- Trading date outside a loaded official NSE holiday calendar year: engine refuses to trade.
- Kill switch: blocks all new entries; optional flatten.
- Daily loss limit or consecutive-loss limit hit: new entries paused for the rest of the day.

## 5. Out of scope for the initial release

- Live order submission (intentionally absent).
- F&O, currency, commodity segments.
- Multi-user accounts and RBAC beyond a single admin token.
