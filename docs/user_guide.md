# User Guide

## Pages

| Page | What it shows / does |
|---|---|
| Dashboard | Capital, available cash, daily and overall P&L, win rate (with CI), profit factor, expectancy, drawdown, open positions, live events, engine counters. A banner appears whenever data is not real. |
| AI Agent Control Center | One card per agent: status, last run, confidence, recommendation, reasoning summary, errors, duration. Below: every opportunity's full workflow with each agent's output and the decision checklist. |
| Live Market Scanner | Watchlist with LTP, change, volume, VWAP, EMA9/21, RSI, ATR, relative volume, spread, trend, 5m trend and current signal (hover for failed conditions). |
| Real-Time News | Stored headlines with sentiment, model, impact, category, mapped stocks, publication vs ingestion time, AI summary (if an LLM is configured) and the original link. MOCK items are badged. |
| Active Trades | Open paper positions (entry, current, stop, target, qty, unrealised P&L, holding time) and recent paper orders. |
| Trade History | Filters, CSV export, and a per-trade explanation (agent workflow, orders, entry features). |
| Backtesting | Strategy, dates, stocks, capital, slippage, spread, brokerage, news policy, variant; single/comparative/split/walk-forward; equity curve, drawdown, metrics, trades. |
| Risk Management | Limits, live usage gauges, kill switch, risk-event log. |
| Strategy Configuration | Versioned JSON editors for trading/risk config and strategy parameters, enable/disable, history. |
| Paper Trading Control | Start/stop/pause/resume with confirmation, data mode, session history, interrupted-session resume. |
| 60-Day Validation | Readiness checks, program status and milestones, daily P&L chart, final readiness report. |

## Admin token

Mutating actions need the backend's `ADMIN_API_TOKEN`. Enter it in the header box; it is kept in
`sessionStorage` for the tab only. Without `ADMIN_API_TOKEN` configured (development) actions are
allowed and `/api/health` warns about it. In production the backend refuses mutations until it is set.

## Quick start without credentials

1. Backend: `cd backend && python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt`
   then `NEWS_PROVIDERS=mock .venv/Scripts/uvicorn app.main:app --reload`.
2. Frontend: `cd frontend && npm install && npm run dev` → http://localhost:5173.
3. Paper Trading Control → mode **Synthetic replay** → Start. Watch the scanner, agents and trades fill
   in. Everything is labelled SYNTHETIC/MOCK.
