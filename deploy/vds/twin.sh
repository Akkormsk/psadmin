#!/usr/bin/env bash
# Test twin control, run from the twin's code dir (~/psadmin-test/deploy/vds).
#   twin.sh up          build and start the twin from ~/psadmin-test, migrate its DB copy
#   twin.sh refresh-db  replace the twin's DB with a fresh copy of the prod DB
set -euo pipefail
cd "$(dirname "$0")"
twin() { docker compose -f compose.test.yml "$@"; }
prod() { docker compose -f "$HOME/psadmin/deploy/vds/compose.yml" "$@"; }

wait_healthy() {
  local status=starting
  for _ in $(seq 1 30); do
    status=$(docker inspect -f '{{.State.Health.Status}}' "$(twin ps -q test-web)")
    [ "$status" = healthy ] && { echo "twin web: healthy"; return 0; }
    sleep 3
  done
  echo "twin web: $status" >&2
  twin logs --tail 50 test-web >&2
  return 1
}

disable_test_hermes() {
  # Do not leave the new web worker pointing to a stopped Gateway during deployment.
  python3 - <<'PY'
from pathlib import Path
import os
p = Path("/home/deploy/psadmin-test.env")
lines = p.read_text().splitlines()
if any(line.startswith("PSADMIN_HERMES_") for line in lines):
    tmp = p.with_suffix(".hermes-release-tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write("\n".join(line for line in lines if not line.startswith("PSADMIN_HERMES_")) + "\n")
    tmp.replace(p)
    p.chmod(0o600)
PY
}

stop_automatic_workers() {
  local service id ids
  for service in test-discovery-mirror test-discovery-collector test-intake-worker; do
    ids="$(docker ps -aq --filter label=com.docker.compose.project=psadmin-test --filter "label=com.docker.compose.service=$service")"
    while IFS= read -r id; do
      [ -n "$id" ] || continue
      docker stop "$id"
      docker rm "$id"
    done <<< "$ids"
  done
}

case "${1:-}" in
  up)
    # Stop only the dedicated TEST Hermes before its shared network namespace changes.
    if docker container inspect psadmin-test-hermes >/dev/null 2>&1; then docker rm -f psadmin-test-hermes >/dev/null; fi
    disable_test_hermes
    twin --profile mcp-pilot stop mcp-pilot
    stop_automatic_workers
    twin build test-web
    twin up -d test-db
    twin run --rm -T test-web python manage.py migrate --noinput
    twin run --rm -T test-web python manage.py initialize_incoming_filter --apply
    twin up -d
    wait_healthy
    ;;
  refresh-db)
    if docker container inspect psadmin-test-hermes >/dev/null 2>&1; then docker rm -f psadmin-test-hermes >/dev/null; fi
    disable_test_hermes
    twin --profile mcp-pilot stop mcp-pilot
    stop_automatic_workers
    twin stop test-web
    twin up -d --wait test-db
    twin exec -T test-db dropdb -U psadmin --if-exists psadmin
    twin exec -T test-db createdb -U psadmin psadmin
    prod exec -T db pg_dump -U psadmin -d psadmin -Fc | twin exec -T test-db pg_restore -U psadmin -d psadmin --no-owner --exit-on-error
    twin run --rm -T test-web python manage.py migrate --noinput
    twin up -d
    wait_healthy
    ;;
  *)
    echo "usage: $0 up|refresh-db" >&2
    exit 2
    ;;
esac
