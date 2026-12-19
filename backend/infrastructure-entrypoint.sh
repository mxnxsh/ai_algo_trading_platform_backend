#!/bin/sh
# Apply database migrations, then start the API. Paper trading only.
set -e
if [ "${LIVE_TRADING_ENABLED:-false}" != "false" ]; then
  echo "LIVE_TRADING_ENABLED must be false in this release" >&2
  exit 1
fi
alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips="*" --no-access-log
