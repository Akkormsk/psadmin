#!/usr/bin/env bash
# Only the explicitly deployed TEST release. Never touches Caddy, PROD, or either DB.
set -euo pipefail
sha="$1"
id="$2"
[[ "$sha" =~ ^[0-9a-f]{40}$ && "$id" =~ ^[0-9]+$ ]]
archive="/home/deploy/mcp-deps-$id.tar.gz"
stage=""
started=0
cleanup() {
  status=$?
  rm -f "$archive"
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  if (( status != 0 && started )); then
    docker compose -f compose.test.yml --profile mcp-pilot stop mcp-pilot || true
  fi
  exit "$status"
}
trap cleanup EXIT
read -r PSADMIN_MCP_TEST_TOKEN_SHA256
[[ "$PSADMIN_MCP_TEST_TOKEN_SHA256" =~ ^[0-9a-f]{64}$ ]]
export PSADMIN_MCP_TEST_TOKEN_SHA256
cd /home/deploy/psadmin-test/deploy/vds
web="$(docker compose -f compose.test.yml ps -q test-web)"
[[ "$web" =~ ^[0-9a-f]+$ ]]
[[ "$(docker exec "$web" cat /app/.release-sha)" == "$sha" ]]
[[ "$(docker inspect -f '{{.State.Health.Status}}' "$web")" == healthy ]]
[[ "$(docker inspect -f '{{.Image}}' "$web")" == "$(docker image inspect -f '{{.Id}}' psadmin-test-test-web)" ]]
available() { awk '/^MemAvailable:/{print $2}' /proc/meminfo; }
(( $(available) >= 655360 ))
(( $(df -Pk /home/deploy | awk 'NR==2 {print $4}') >= 2097152 ))
docker compose -f compose.test.yml --profile mcp-pilot stop mcp-pilot
stage="$(mktemp -d /home/deploy/mcp-deps.XXXXXXXX)"
tar -xzf "$archive" -C "$stage"
test -d "$stage/mcp"
# Preserve previous dependency directory without touching app release or data.
if [[ -d /home/deploy/psadmin-mcp-pilot-deps ]]; then
  mv /home/deploy/psadmin-mcp-pilot-deps "/home/deploy/psadmin-mcp-pilot-deps.previous-$id"
fi
mv "$stage" /home/deploy/psadmin-mcp-pilot-deps
stage=""
(( $(available) >= 655360 ))
started=1
docker compose -f compose.test.yml --profile mcp-pilot up -d --no-build --no-deps --force-recreate mcp-pilot
pilot="$(docker compose -f compose.test.yml --profile mcp-pilot ps -q mcp-pilot)"
[[ "$pilot" =~ ^[0-9a-f]+$ ]]
for i in $(seq 1 60); do
  (( $(available) >= 262144 ))
  [[ "$(docker inspect -f '{{.State.Running}}' "$pilot")" == true ]]
  if docker exec "$pilot" test -S /mcp-socket/mcp.sock; then
    docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "$pilot"
    echo "Isolated MCP socket ready"
    exit 0
  fi
  sleep 2
done
exit 1
