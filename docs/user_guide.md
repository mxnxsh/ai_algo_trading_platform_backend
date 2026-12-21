# User Guide

## Pages

| Page | What it does |
|---|---|
| Dashboard | Capital, P&L, win rate (with CI), profit factor, drawdown, open positions, live events. |
| Live Market | Scanner: LTP, VWAP, EMAs, RSI, ATR, spread, trend, current signal. |
| AI Agent Control Center | Monitor: per-agent status and the full decision workflow of every opportunity. Agent management: enable/disable (with dependency rules), model and fallback, timeout, retries, confidence threshold, recent errors, tokens, decision history. |
| AI Model Management | Providers (OpenAI, Ollama, OpenAI-compatible, local Hugging Face) with write-only keys; models with temperature, timeout, retries, fallback; connectivity test; default model; usage, latency, tokens and errors. |
| Strategy Management | Active strategy, parameters (periods, entry/exit conditions, R:R, stop/target methods, time window), versions and rollback, new instances from templates. |
| Backtesting | Runs on the current DB configuration plus form overrides. |
| Paper Trading | Trading Mode Control Center: mode cards, provider choice, start/pause/resume/stop, pending-config safe transition, paper settings, portfolio reset, history, live-activation request (always denied). Tabs: Active trades, 60-day validation. |
| Trade History | Filters, per-trade explanation, config snapshot per trade, CSV export. |
| Real-Time News | Headlines, sentiment, impact, symbols, provider status. |
| Risk Management | Usage gauges, kill switch, hard limits, risk/capital/session editors, risk events. |
| Trading Universe | Nifty 50, Nifty Next 50 and custom lists, liquidity filters, eligibility validation, activation. |
| Provider Management | Market data and news providers: add, enable, credentials, test, role (primary/fallback), refresh settings, Dhan instrument sync. |
| System Settings | Health, calendar (holidays per confirmed year), session, freshness, WebSocket, logging, agent execution, notifications. |
| Configuration Audit Logs | Every attempted change with diff and rollback. |

## Admin token

Mutating actions need the backend's `ADMIN_API_TOKEN`. Enter it in the header box; it is kept in
`sessionStorage` for the tab only. Without `ADMIN_API_TOKEN` configured (development) actions are
allowed and `/api/health` warns about it. In production the backend refuses mutations until it is set.

## Quick start without credentials

1. Backend: `cd backend && python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt`
   then `NEWS_PROVIDERS=mock .venv/Scripts/uvicorn app.main:app --reload`.
2. Frontend (separate repo cloned into `./frontend`): `cd frontend && npm install && npm run dev` → http://localhost:5173.
3. Paper Trading → provider **synthetic-replay** → Start. Watch the scanner, agents and trades fill
   in. Everything is labelled SYNTHETIC/MOCK.
