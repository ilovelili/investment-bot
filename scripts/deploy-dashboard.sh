#!/usr/bin/env bash
set -euo pipefail

source_dir=$(cd "$(dirname "$0")/.." && pwd)
runtime="$HOME/investment-bot"
compose=(docker compose --project-name investment-bot --env-file "$runtime/.env" -f "$source_dir/compose.yaml")
exec 9>"$runtime/.dashboard-deploy.lock"
flock -n 9

services=(approval worker)
previous=()
for service in "${services[@]}"; do
  container=$("${compose[@]}" ps -a -q "$service")
  image=""
  if [[ -n "$container" ]]; then
    image=$(docker inspect --format '{{.Image}}' "$container")
  fi
  previous+=("$image")
done

"${compose[@]}" build --build-arg "RELEASED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${services[@]}"

verify_worker() {
  "${compose[@]}" exec -T worker python - "$started" <<'CHECK'
import sys
from trading.common import connect

with connect() as db:
    if not db.execute(
        "SELECT 1 FROM snapshots WHERE name='portfolio' AND refreshed_at > %s",
        (sys.argv[1],),
    ).fetchone():
        raise RuntimeError("Waiting for a fresh portfolio snapshot")
CHECK
}

verify() {
  "${compose[@]}" exec -T approval python - <<'PY'
import base64
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

base = "http://127.0.0.1:8000"
try:
    urlopen(base + "/trading/orders", timeout=5)
except HTTPError as error:
    if error.code != 401:
        raise
else:
    raise RuntimeError("Order dashboard must require login")

login = f'{os.environ["OWNER_USERNAME"]}:{os.environ["OWNER_PASSWORD"]}'
headers = {"Authorization": "Basic " + base64.b64encode(login.encode()).decode()}
for path, text in [
    ("/trading/orders", b"Order History & Monitoring"),
    ("/trading/controls", b"Order controls"),
]:
    with urlopen(Request(base + path, headers=headers), timeout=5) as response:
        if text not in response.read():
            raise RuntimeError(f"Unexpected page at {path}")
PY
}

started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if "${compose[@]}" up -d --no-deps --no-build "${services[@]}"; then
  for ((attempt = 0; attempt < 15; attempt++)); do
    if verify && verify_worker; then
      echo "Dashboard and worker deployment verified."
      exit 0
    fi
    sleep 2
  done
fi

echo "Deployment verification failed. Restoring previous services." >&2
restore=()
for index in "${!services[@]}"; do
  service=${services[index]}
  if [[ -n "${previous[index]}" ]]; then
    docker tag "${previous[index]}" "investment-bot-$service:latest"
    restore+=("$service")
  else
    "${compose[@]}" rm -sf "$service"
  fi
done
if (( ${#restore[@]} )); then
  "${compose[@]}" up -d --no-deps --no-build --force-recreate "${restore[@]}"
fi
exit 1
