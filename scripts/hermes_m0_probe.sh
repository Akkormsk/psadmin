#!/usr/bin/env bash
# Isolated, offline M0 probe; never start PSADMIN or modify its containers.
set -euo pipefail
export LC_ALL=C
name="psadmin-hermes-m0-probe"
image="${HERMES_PROBE_IMAGE:-nousresearch/hermes-agent:stable}"
[[ "$image" =~ ^nousresearch/hermes-agent(:stable|@sha256:[0-9a-f]{64})$ ]] || { echo "Invalid official probe image"; exit 2; }
# Temporary experiment defaults; override per run, not application invariants.
memory_mib=${HERMES_PROBE_MEMORY_MIB:-512}
reserve_mib=${HERMES_PROBE_RESERVE_MIB:-256}
disk_mib=${HERMES_PROBE_DISK_MIB:-8192}
cpu_limit=${HERMES_PROBE_CPU_LIMIT:-1}
for value in "$memory_mib" "$reserve_mib" "$disk_mib"; do
  [[ "$value" =~ ^[1-9][0-9]{0,5}$ ]] || { echo 'Invalid probe resource setting'; exit 2; }
done
[[ "$cpu_limit" =~ ^[0-9]+(\.[0-9]+)?$ ]] || exit 2
reserve_kib=$(( (memory_mib + reserve_mib) * 1024 ))
disk_kib=$(( disk_mib * 1024 ))
abort_kib=$(( reserve_mib * 1024 ))
preflight() {
  free -h
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}'
  local available docker_root free_disk
  available=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
  docker_root=$(docker info --format '{{.DockerRootDir}}')
  free_disk=$(df -Pk "$docker_root" | awk 'NR==2 {print $4}')
  printf 'Available RAM KiB: %s; Docker disk free KiB: %s\n' "$available" "$free_disk"
  if (( available < reserve_kib || free_disk < disk_kib )); then
    echo "BLOCKED: need $((memory_mib + reserve_mib)) MiB available RAM and $disk_mib MiB Docker disk free; no workload started."
    return 1
  fi
}
if docker container inspect "$name" >/dev/null 2>&1; then
  echo 'BLOCKED: probe container already exists; inspect manually.'
  exit 1
fi
preflight
# Monitor host memory during the image download as well as the container run.
timeout 300 docker pull "$image" &
pull_pid=$!
while kill -0 "$pull_pid" 2>/dev/null; do
  available=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
  if (( available < abort_kib )); then
    echo "ABORT: host available RAM below $reserve_mib MiB during pull"
    kill "$pull_pid" 2>/dev/null || true
    wait "$pull_pid" || true
    exit 1
  fi
  sleep 2
done
wait "$pull_pid"
digest=$(docker image inspect --format '{{index .RepoDigests 0}}' "$image")
echo "Pinned probe image: $digest"
preflight
# Anonymous volume belongs only to this disposable probe; no host mounts or credentials.
cleanup() {
  docker inspect --format 'Probe state: {{.State.Status}} OOMKilled={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}' "$name" 2>/dev/null || true
  docker rm -fv "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
docker run -d --name "$name" --restart=no --memory="${memory_mib}m" --memory-swap="${memory_mib}m" --cpus="$cpu_limit" --pids-limit=128 --network=none --log-opt max-size=5m --log-opt max-file=1 -v /opt/data -e API_SERVER_ENABLED=true -e API_SERVER_HOST=127.0.0.1 -e API_SERVER_KEY="$(openssl rand -hex 32)" -e HERMES_GATEWAY_NO_SUPERVISE=1 "$digest" gateway run >/dev/null
ready=0
for i in $(seq 1 18); do
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "$name" || true
  available=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
  if (( available < abort_kib )); then echo "ABORT: host available RAM below $reserve_mib MiB"; exit 1; fi
  if docker exec "$name" /opt/hermes/.venv/bin/python -c 'import json,urllib.request; assert json.load(urllib.request.urlopen("http://127.0.0.1:8642/health", timeout=2))["status"]=="ok"' 2>/dev/null; then
    ready=1
    break
  fi
  if [[ $(docker inspect --format '{{.State.Running}}' "$name") != true ]]; then break; fi
  sleep 5
done
if (( ready == 0 )); then
  echo 'FAIL: gateway health not confirmed; no model configured.'
  docker logs --tail 35 "$name" 2>&1 || true
  exit 1
fi
echo 'PASS: offline gateway liveness (not model readiness).'
for i in $(seq 1 6); do
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "$name"
  docker exec "$name" sh -c 'cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.events' || true
  available=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
  if (( available < abort_kib )); then echo "ABORT: host available RAM below $reserve_mib MiB"; exit 1; fi
  sleep 5
done
free -h
echo 'Offline probe completed; cleanup removes only disposable container and its anonymous volume. Image retained.'
