#!/bin/sh
# Container start: apply migrations, seed teams/keys/prompts (idempotent), then serve.
set -eu

if [ "${GATEWAY_SKIP_MIGRATIONS:-false}" != "true" ]; then
  alembic upgrade head
  gateway-seed
fi

exec uvicorn gateway.main:app_factory --factory \
  --host 0.0.0.0 --port "${PORT:-8000}" \
  --workers 1 --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}" \
  --no-access-log
