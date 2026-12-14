#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
container=$(docker run -d --rm \
  -e POSTGRES_PASSWORD=test-db -e POSTGRES_DB=trading_test \
  -e MCP_DB_PASSWORD=test-db -e OWNER_DB_PASSWORD=test-db -e WORKER_DB_PASSWORD=test-db \
  -p 127.0.0.1::5432 \
  -v "$PWD/init-db.sh:/docker-entrypoint-initdb.d/10-trading.sh:ro" \
  -v "$PWD/hourly.sql:/docker-entrypoint-initdb.d/30-hourly.sql:ro" postgres:17)
trap 'docker stop "$container" >/dev/null' EXIT
for ((attempt = 0; attempt < 30; attempt++)); do
  if docker exec "$container" pg_isready -h 127.0.0.1 -U postgres -d trading_test >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
address=$(docker port "$container" 5432/tcp)
TEST_PG=1 PGDATABASE=trading_test PGHOST=127.0.0.1 PGPORT="${address##*:}" \
  uv run --locked python -m unittest discover -s tests -v
