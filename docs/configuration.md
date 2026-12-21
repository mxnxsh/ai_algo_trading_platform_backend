# Configuration Management

Every trading, risk, agent, AI-model, strategy, provider, universe and system setting lives in MySQL
and is edited from the dashboard. Python holds only seed defaults (used once on an empty database)
and the non-configurable hard safety limits.

## Domains and tables

| Domain | Table | Dashboard page | Reaches a running session |
|---|---|---|---|
| `system` (market_calendar, session, data_freshness, websocket, logging, agent_execution, notifications) | `system_configs` | System Settings | session & freshness: safe transition; others immediately |
| `trading_mode` (paper, backtesting, live) | `trading_mode_configs` | Paper Trading | next session (capital: next session / reset) |
| `risk` (default) | `risk_configs` | Risk Management | safe transition |
| `agent` (7 agents) | `agent_configs` | AI Agent Control Center → Agent management | safe transition |
| `ai_provider`, `ai_model` | `ai_providers`, `ai_models` (+ `ai_usage_logs`) | AI Model Management | immediately |
| `strategy` | `strategies` + `strategy_configs` | Strategy Management | safe transition |
| `market_data_provider` | `market_data_providers` | Provider Management | next session |
| `news_provider` | `news_providers` | Provider Management | immediately (hot reload) |
| `universe` | `trading_universe` | Trading Universe | next session |

Every entity has: unique id, name, current `value`, `validation_rules` (JSON schema + hard limits),
`version`, `enabled`, `created_at`, `updated_at`. Each saved version is copied to
`configuration_versions`; every attempt (applied, rejected, needs confirmation, denied) is written to
`configuration_audit_logs` with actor, role, client IP, versions and detail. Credential values are
never logged or returned.

## Write pipeline (`app/configuration/service.py`)

1. **Permission**: admin role required (`ADMIN_API_TOKEN`); `OPERATOR_API_TOKEN` can control the engine and run backtests but not change configuration.
2. **Schema validation**: Pydantic models in `app/configuration/schemas.py`; unknown keys are rejected.
3. **Hard limits** (`app/configuration/hard_limits.py`): e.g. risk/trade ≤ 1%, daily loss ≤ 3%, ≤ 5 open positions, min R:R ≥ 1.0, no leverage, square-off ≤ 15:20, no overnight, live cannot be enabled. They are code constants on purpose.
4. **Dependencies**: risk/decision/monitoring/technical agents cannot be disabled; an agent required by the enabled strategy cannot be disabled; a strategy cannot be activated while an agent it needs is disabled; models must exist and fallback chains cannot cycle; deterministic agents cannot get a model; a mock provider cannot be the fallback for real data; the active universe cannot be empty or exceed 150 symbols.
5. **Impact assessment**: risk increases, looser filters, widened entry windows, staler data, capital or execution-model changes, disabling agents, changing the active strategy or universe all return `409 CONFIRMATION_REQUIRED` with the list of impacts. The dashboard shows them and resends with `confirm: true`.
6. **Optimistic concurrency**: `expected_version` must match, otherwise `409 VERSION_CONFLICT`.
7. **Persist** new value and version, version row, audit row; listeners hot-apply safe domains.

Rollback re-applies an old version through the same pipeline, so it is validated against today's
rules and hard limits.

## Active-session protection and snapshots

At session start the engine calls `resolver.resolve()` and stores the result as an immutable snapshot
in `trading_configs` (`version`, `config_hash`, `sources` = version of every contributing config).
The session runs on that snapshot. Signals, agent runs, positions and trades carry
`config_snapshot_version`, so every trade keeps the exact configuration that produced it.

Saving a session-protected setting while a session runs updates MySQL but not the engine; the
dashboard shows "pending config changes". **Apply safely** (`POST /api/engine/apply-config`) requires
a PAUSED engine with no pending entry orders, creates a new snapshot and rebuilds strategy, agents and
execution model. Open positions keep their stops and targets. Universe, virtual capital and market
data provider changes are deferred to the next session.

## Secrets

Credentials (Dhan, Marketaux, AI provider keys, notification webhook) are encrypted with Fernet
using `CONFIG_ENCRYPTION_KEY` (required in production; a development key file is generated under
`data/secrets/` otherwise). API responses expose only `credentials_set`, field names and a 4-character
hint. Environment variables (`DHAN_*`, `MARKETAUX_API_TOKEN`, `OPENAI_API_KEY`) are read once to seed
an empty database.

Generate a key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
Losing the key makes stored credentials unreadable (re-enter them in the dashboard).

## Trading modes

- **Paper**: enable/disable, virtual capital, execution model, auto-resume; start/pause/resume/stop;
  reset portfolio (stopped engine, confirmation, history kept); history per session.
- **Backtesting**: defaults; backtests resolve the current database configuration and store its
  sources on the backtest row.
- **Live**: draft settings only (broker account, capital allocation, daily loss, per-trade risk, max
  positions). `POST /api/trading-mode/live/activation-request` evaluates backend authorisation, broker
  authentication, regulatory/broker eligibility attestations, risk configuration and confirmation, logs
  the attempt and is **always denied** in this release (`LIVE_ORDER_PATH_AVAILABLE = False`).

## AI models

Providers: OpenAI, Ollama, any OpenAI-compatible API, local Hugging Face (FinBERT). Models have
model id, temperature, max tokens, timeout, retries and a fallback model. The router
(`app/llm/router.py`) applies retries, walks the fallback chain and logs every call (latency, tokens,
errors) in `ai_usage_logs`. Models write news summaries and post-decision explanations only.

## Trading universe

Seeded: `CORE15` (active), `NIFTY50` and `NIFTY_NEXT50` from the official niftyindices.com lists
(refreshable from the dashboard), plus custom watchlists. Filters: traded value, volume, spread,
price range, ATR% range. In a Dhan session only symbols that PASS on the warm-up history and have a
Dhan security id are traded; failures are logged as `SYMBOLS_EXCLUDED_BY_ELIGIBILITY`.
