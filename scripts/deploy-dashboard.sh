#!/usr/bin/env bash
set -euo pipefail

source_dir=$(cd "$(dirname "$0")/.." && pwd)
runtime="$HOME/investment-bot"
compose=(docker compose --project-name investment-bot --env-file "$runtime/.env" -f "$source_dir/compose.yaml")
exec 9>"$runtime/.dashboard-deploy.lock"
flock -n 9

previous=$(docker inspect --format '{{.Image}}' investment-bot-approval-1)
image=investment-bot-approval:latest

# Build before replacing the running service, using the checked-out commit.
"${compose[@]}" build approval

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

if "${compose[@]}" up -d --no-deps --no-build approval; then
  for ((attempt = 0; attempt < 10; attempt++)); do
    if verify; then
      echo "Dashboard deployment verified."
      exit 0
    fi
    sleep 2
  done
fi

echo "Dashboard verification failed. Restoring the previous image." >&2
docker tag "$previous" "$image"
docker compose --project-name investment-bot --env-file "$runtime/.env" \
  -f "$runtime/compose.yaml" up -d --no-deps --no-build approval
exit 1
