# ai_algo_trading_platform_backend

AI Algo Trading – NSE scalping research & paper-trading platform (backend, engine, infrastructure, docs).
Frontend: [ai_algo_trading_platform_frontend](https://github.com/mxnxsh/ai_algo_trading_platform_frontend), cloned into `./frontend`.

A multi-agent (LangGraph) research platform that tests whether AI filtering adds a cost-adjusted edge
to an NSE cash-equity scalping strategy. **Paper trading only.** There is no live order path, the
backend refuses to start with `LIVE_TRADING_ENABLED=true`, and nothing here promises profit.

## What is in the box

| Area | Status |
|---|---|
| Quant engine: indicators, VWAP pullback strategy, ORB (disabled), charges, sizing, risk engine | working, tested |
| LangGraph workflow: 7 agents, parallel fan-out, timeouts, retries, fail-closed, audit trail, checkpoint resume, dedupe | working, tested |
| PaperBroker: market/limit/SL-M, cancel/modify, partial fills, latency, slippage, spread, charges, OCO brackets, reconciliation, restart recovery | working, tested |
| Backtester: same components, simulated clock, 60/20/20 split, walk-forward, variants A–D, metrics with CIs, research XGBoost model | working, tested on synthetic data |
| News service: NSE RSS, Marketaux, MOCK; dedupe, symbol mapping, sentiment (FinBERT optional, lexicon fallback), classification, impact, freshness; optional LLM summaries | working, tested with mocked HTTP |
| Market data: MOCK, CSV import/replay, Dhan REST + WebSocket adapter | MOCK/CSV working; **Dhan adapter untested against the real API (no credentials)** |
| 60-day validation: readiness gate, program, daily/final reports, agent analytics | working, tested (cannot start without real data, by design) |
| React (JavaScript) dashboard: 11 pages, WebSocket live updates | working, tested |
| MySQL migrations, Docker Compose, Nginx, GitHub Actions | migration verified on SQLite + MySQL offline DDL; **images not built here (Docker daemon not running)** |

## Layout

```
backend/app/        agents/ market_data/ indicators/ scanner/ strategies/ risk/ execution/
                    paper_trading/ backtesting/ portfolio/ analytics/ news/ llm/ validation/
                    database/ api/ websocket/ core/ services/ main.py
backend/tests/      125 pytest tests      backend/alembic/   migrations
frontend/           (separate repo) src/ pages/ components/ ... e2e/ (Chrome end-to-end)
infrastructure/     docker/backend.Dockerfile  nginx/
data/               calendar/nse_holidays.csv  historical/  news/  exports/
docs/               requirements, architecture, agents, strategy, backtesting, risk_management,
                    deployment, paper_trading, user_guide, implementation_checklist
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

Open **Paper Trading Control**, choose **Synthetic replay**, confirm Start. All data in that mode is
labelled SYNTHETIC.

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
```

## Credentials still required for real operation

| Credential | Needed for |
|---|---|
| `DHAN_CLIENT_ID`, `DHAN_ACCESS_TOKEN` + Dhan Data API subscription | live market data, historical 1m data, the 60-day validation |
| `MARKETAUX_API_TOKEN` (optional) | licensed news API; NSE RSS needs no key |
| `OPENAI_API_KEY` or a local Ollama (optional) | news summaries only |
| `ADMIN_API_TOKEN` | required in production for any state-changing action |

See `docs/paper_trading.md` for the validation procedure and `docs/risk_management.md` for the
regulatory notes.
