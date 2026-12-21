# ai_algo_trading_platform_backend

AI Algo Trading – NSE scalping research & paper-trading platform (backend, engine, infrastructure, docs).
Frontend: [ai_algo_trading_platform_frontend](https://github.com/mxnxsh/ai_algo_trading_platform_frontend), cloned into `./frontend`.

A multi-agent (LangGraph) research platform that tests whether AI filtering adds a cost-adjusted edge
to an NSE cash-equity scalping strategy. **Paper trading only.** There is no live order path, the
backend refuses to start with `LIVE_TRADING_ENABLED=true`, and nothing here promises profit.

## What is in the box

| Area | Status |
|---|---|
| Configuration management: every setting in MySQL, edited from the dashboard; validation, hard safety limits, dependency checks, confirmation for high-impact changes, versions, rollback, audit log, encrypted credentials, per-session snapshots with safe transition | working, tested (backend + Chrome) |
| Quant engine: indicators (configurable periods), VWAP pullback, ORB and EMA trend strategies (one active at a time), charges, sizing, risk engine | working, tested |
| LangGraph workflow: 7 agents, parallel fan-out, timeouts, retries, fail-closed, audit trail, checkpoint resume, dedupe | working, tested |
| PaperBroker: market/limit/SL-M, cancel/modify, partial fills, latency, slippage, spread, charges, OCO brackets, reconciliation, restart recovery | working, tested |
| Backtester: same components, simulated clock, 60/20/20 split, walk-forward, variants A–D, metrics with CIs, research XGBoost model | working, tested on synthetic data |
| AI models: OpenAI, Ollama, OpenAI-compatible, local FinBERT; default/fallback models, timeouts, retries, connectivity test, token/latency/error log | working; tested with mocked HTTP (no API keys here) |
| News service: NSE and BSE announcement RSS, Marketaux, licensed RSS, MOCK; primary/fallback roles; dedupe, symbol mapping, sentiment (FinBERT optional, lexicon fallback), classification, impact, freshness; optional LLM summaries | working, tested with mocked HTTP |
| Market data: MOCK, CSV import/replay, Dhan REST + WebSocket adapter | MOCK/CSV working; **Dhan adapter untested against the real API (no credentials)** |
| 60-day validation: readiness gate, program, daily/final reports, agent analytics | working, tested (cannot start without real data, by design) |
| Trading universe: Nifty 50 / Next 50 (official lists), custom watchlists, liquidity filters, eligibility validation | working, tested |
| React (JavaScript) dashboard: 14 sections, schema-driven settings forms, WebSocket live updates | working; unit-tested and driven end to end in Chrome |
| MySQL migrations (0001, 0002), Docker Compose, Nginx, GitHub Actions | migrations verified on SQLite (upgrade, downgrade, drift check) + MySQL offline DDL; **images not built here (Docker daemon not running)** |

## Layout

```
backend/app/        agents/ market_data/ indicators/ scanner/ strategies/ risk/ execution/
                    paper_trading/ backtesting/ portfolio/ analytics/ news/ llm/ validation/
                    configuration/ universe/ database/ api/ websocket/ core/ services/ main.py
backend/tests/      pytest suite          backend/alembic/   migrations 0001, 0002
frontend/           (separate repo) src/ pages/ components/ ... e2e/ (Chrome end-to-end)
infrastructure/     docker/backend.Dockerfile  nginx/
data/               calendar/ (seed)  universe/ (official index lists)  historical/  news/  exports/
docs/               requirements, architecture, agents, configuration, strategy, backtesting,
                    risk_management, deployment, paper_trading, user_guide, implementation_checklist
scripts/            sync_dhan_instruments.py import_csv.py run_backtest.py validation_report.py
```

## Run locally (no credentials needed)

```
# backend (Python 3.12+)
cd backend
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt        # Linux/macOS: .venv/bin/pip
set NEWS_PROVIDERS=mock                                  # or export NEWS_PROVIDERS=mock
.venv/Scripts/uvicorn app.main:app --reload --port 8000  # SQLite at data/dev.sqlite3

# frontend (Node 20+), separate repository
git clone git@github.com:mxnxsh/ai_algo_trading_platform_frontend.git frontend
cd frontend
npm install
npm run dev                                              # http://localhost:5173
```

Open **Paper Trading**, choose the **synthetic-replay** provider, confirm Start. All data in that mode
is labelled SYNTHETIC. Every setting (risk, agents, models, strategies, providers, universe, calendar)
is edited from the dashboard; see `docs/configuration.md`.

## Run with Docker

```
git clone git@github.com:mxnxsh/ai_algo_trading_platform_frontend.git frontend   # once
cp .env.example .env    # set ADMIN_API_TOKEN, MySQL passwords, optional DHAN_* / MARKETAUX_API_TOKEN
docker compose up -d --build
# http://localhost:8080
```

## Tests

```
cd backend && .venv/Scripts/python -m pytest -q
cd frontend && npm test && npm run build
cd frontend && npm run e2e   # real Chrome; backend on :8000 with a fresh DB and NEWS_PROVIDERS=mock, Vite on :5173
```

## Credentials still required for real operation

Broker, news and AI credentials are entered in the dashboard and stored encrypted in MySQL. The
matching environment variables only seed an empty database.

| Credential | Needed for |
|---|---|
| Dhan client id + access token, with a Dhan Data API subscription | live market data, historical 1m data, the 60-day validation |
| Marketaux API token (optional) | licensed news API; NSE/BSE RSS need no key |
| OpenAI API key or a local Ollama (optional) | news summaries and decision explanations only |
| `ADMIN_API_TOKEN` (env) | required in production for configuration changes; `OPERATOR_API_TOKEN` allows engine control only |
| `CONFIG_ENCRYPTION_KEY` (env) | required in production; encrypts stored credentials |

See `docs/paper_trading.md` for the validation procedure and `docs/risk_management.md` for the
regulatory notes.
