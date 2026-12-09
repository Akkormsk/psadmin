#!/usr/bin/env bash
# Disposable VDS probe. No app deploy, proxy changes, image pull or real DB.
set -euo pipefail
export LC_ALL=C
id="$1"
sha="$2"
[[ "$id" =~ ^[0-9]+$ && "$sha" =~ ^[0-9a-f]{40}$ ]] || exit 2
name="psadmin-mcp-probe-$id"
bundle="/home/deploy/$name.tar.gz"
stage=""
owned=0
cleanup() {
  status=$?
  if (( owned )); then
    docker inspect --format 'Probe state: {{.State.Status}} OOMKilled={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}' "$name" 2>/dev/null || true
    docker rm -f "$name" >/dev/null 2>&1 || true
  fi
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  rm -f -- "$bundle"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
memory_mib=${MCP_PROBE_MEMORY_MIB:-384}
reserve_mib=${MCP_PROBE_RESERVE_MIB:-256}
cpu=${MCP_PROBE_CPU:-0.5}
[[ "$memory_mib" =~ ^[1-9][0-9]{0,3}$ && "$reserve_mib" =~ ^[1-9][0-9]{0,3}$ && "$cpu" =~ ^[0-9]+(\.[0-9]+)?$ ]] || exit 2
available() { awk '/^MemAvailable:/{print $2}' /proc/meminfo; }
preflight() {
  local avail disk
  avail=$(available)
  disk=$(df -Pk /home/deploy | awk 'NR==2 {print $4}')
  echo "Available RAM KiB: $avail; free disk KiB: $disk"
  (( avail >= (memory_mib + reserve_mib)*1024 && disk >= 2097152 ))
}
free -h
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}'
preflight || { echo "BLOCKED: insufficient headroom; no container started"; exit 1; }
test_web=$(docker ps -q --filter label=com.docker.compose.project=psadmin-test --filter label=com.docker.compose.service=test-web)
[[ "$test_web" =~ ^[0-9a-f]+$ ]] || { echo "BLOCKED: expected exactly one TEST web"; exit 1; }
image=$(docker inspect -f '{{.Image}}' "$test_web")
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
echo "Existing TEST image: $image; candidate source: $sha"
docker container inspect "$name" >/dev/null 2>&1 && { echo "BLOCKED: probe name exists"; exit 1; }
stage=$(mktemp -d /home/deploy/psadmin-mcp-probe.XXXXXXXX)
umask 077
tar -xzf "$bundle" -C "$stage"
test "$(cat "$stage/source-sha")" = "$sha"
test ! -e "$stage/src/.env"
test ! -e "$stage/src/db.sqlite3"
preflight || { echo "BLOCKED: insufficient headroom after unpack"; exit 1; }
# Reuse the existing locally cached image with no inherited container env,
# no published port, no external network, no DB/service volumes.
docker run -d --pull=never --name "$name" --restart=no --network=none \
  --memory="${memory_mib}m" --memory-swap="${memory_mib}m" --cpus="$cpu" --pids-limit=128 \
  --read-only --cap-drop=ALL --security-opt no-new-privileges --no-healthcheck \
  --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,nodev,size=64m \
  --log-opt max-size=2m --log-opt max-file=1 \
  --mount "type=bind,src=$stage,dst=/probe,readonly" --workdir /probe/src \
  -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e DB_ENGINE=sqlite -e DJANGO_SECRET_KEY=ci-only \
  -e PYTHONPATH=/probe/deps:/probe/src -e MCP_TEST_TLS_CERT=/probe/cert.pem -e MCP_TEST_TLS_KEY=/probe/key.pem \
  --entrypoint python "$image" manage.py test tenders.test_assistant_mcp_http --noinput -v 2 >/dev/null
owned=1
for ((i=0;i<75;i++)); do
  if (( $(available) < reserve_mib*1024 )); then
    echo "ABORT: host reserve crossed; removing isolated probe"
    exit 1
  fi
  [[ "$(docker inspect -f '{{.State.Running}}' "$name")" == true ]] || break
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "$name" || true
  sleep 2
done
if [[ "$(docker inspect -f '{{.State.Running}}' "$name")" == true ]]; then
  echo "ABORT: probe exceeded runtime"; exit 1
fi
docker logs "$name" 2>&1
status=$(docker inspect -f '{{.State.ExitCode}}' "$name")
[[ "$(docker inspect -f '{{.State.OOMKilled}}' "$name")" == false && "$status" == 0 ]]
echo "PASS: isolated HTTPS MCP on VDS, no external endpoint or real data"
free -h
