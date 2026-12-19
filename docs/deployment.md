# Deployment

## Docker Compose (single host)

Services: `mysql` (8.4), `redis` (7), `backend` (FastAPI + engine), `frontend` (static build on
nginx), `nginx` (reverse proxy on `${HTTP_PORT:-8080}`).

```
cp .env.example .env        # set ADMIN_API_TOKEN, MYSQL_PASSWORD, MYSQL_ROOT_PASSWORD, credentials
docker compose up -d --build
docker compose ps           # all services healthy
open http://localhost:8080
```

- The backend entrypoint refuses `LIVE_TRADING_ENABLED != false`, runs `alembic upgrade head`, then
  starts uvicorn.
- Health checks: MySQL ping, Redis ping, backend `/api/health`, nginx proxies `/api/health`.
- Persistent volumes: `mysql_data`, `redis_data`, `app_data` (`/data`: LangGraph checkpoints, exports).
  `data/calendar` and `data/historical` are bind-mounted read-only.
- Logs: JSON lines on stdout, rotated by Docker (`20m × 5`). Secrets are redacted by the formatter.
- Restart policy `unless-stopped`. After a restart the dashboard offers to resume the interrupted
  session (or set `ENGINE_AUTOSTART=true`).
- FinBERT: build with `INSTALL_FINBERT=true` (adds torch + transformers, ~2 GB). The model downloads
  from Hugging Face on first use.
- `/docs` (OpenAPI) is blocked at nginx; reach it inside the network if needed.

## Migrations

```
cd backend
DATABASE_URL=mysql+pymysql://user:pass@host/db alembic upgrade head
alembic revision --autogenerate -m "describe change"   # after model changes
alembic check                                          # CI fails on drift
```

Back up MySQL before migrating: `docker compose exec mysql mysqldump -u root -p algotrading > backup.sql`.

## CI/CD (GitHub Actions)

`.github/workflows/ci.yml`: ruff, Alembic upgrade + drift check on MySQL 8.4, DB tests on MySQL,
full pytest with Redis, frontend tests + build, a no-TypeScript guard, compose validation and image
builds. Add a deploy job (e.g. push to ECR) once you choose a target.

## AWS reference architecture

| Component | AWS service |
|---|---|
| Backend container | ECS on Fargate (1 task: the engine is a single writer; do not scale horizontally) |
| Frontend | S3 + CloudFront, or the nginx container behind the ALB |
| Load balancer | ALB with HTTPS (ACM), WebSocket idle timeout ≥ 300 s |
| Database | RDS for MySQL 8, Multi-AZ, automated backups, encryption at rest |
| Cache | ElastiCache for Redis (optional; the app degrades without it) |
| Secrets | Secrets Manager → ECS task environment (`DHAN_*`, `ADMIN_API_TOKEN`, DB password) |
| Checkpoints | EFS mount at `/data` |
| Logs/metrics | CloudWatch Logs; alarms on `/api/health` and on CRITICAL risk events |
| Network | private subnets for ECS/RDS/Redis, NAT gateway with an **Elastic IP** (needed if a broker requires a static whitelisted IP for API access) |
| Region | ap-south-1 (Mumbai) for latency to NSE/broker |

Run exactly one backend task. Two engines would each hold a PaperBroker and could duplicate trades;
DB uniqueness on signal keys limits the damage but the design assumes a single engine.
