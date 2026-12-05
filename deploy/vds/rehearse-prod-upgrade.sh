#!/usr/bin/env bash
# VDS rehearsal. The only access to the live database is SELECT and pg_dump.
# No bind mounts, credentials or networking from the live application are shared.
set -euo pipefail
umask 077

expected_sha="${1:?Expected deployed TEST SHA required}"
guard_script="${2:?Preservation check script required}"
[[ "$expected_sha" =~ ^[0-9a-f]{40}$ ]]
[ -f "$guard_script" ]
actual_sha="$(docker exec psadmin-test-test-web-1 cat /app/.twin-version | sed -n 's/^sha=//p')"
[ "$actual_sha" = "$expected_sha" ] || { echo "TEST image has a different SHA."; exit 2; }

prod_db="$(docker ps -q --filter label=com.docker.compose.project=psadmin --filter label=com.docker.compose.service=db)"
[[ "$prod_db" =~ ^[0-9a-f]+$ ]] || { echo "Expected exactly one running PROD database."; exit 2; }
app_image="$(docker inspect -f '{{.Image}}' psadmin-test-test-web-1)"
db_image="$(docker inspect -f '{{.Image}}' "$prod_db")"
db_limit="$(docker inspect -f '{{.HostConfig.Memory}}' psadmin-test-test-db-1)"
app_limit="$(docker inspect -f '{{.HostConfig.Memory}}' psadmin-test-test-web-1)"
[ "$db_limit" -gt 0 ] && [ "$app_limit" -gt 0 ]
available_memory="$(awk '/^MemAvailable:/ {printf "%.0f", $2*1024}' /proc/meminfo)"
required_memory="$((db_limit + app_limit))"
# Leave another pair's worth of headroom for the services already running.
[ "$available_memory" -ge "$((2 * required_memory))" ] || { echo "Insufficient host headroom for rehearsal."; exit 2; }

size="$(docker exec -e PGOPTIONS='-c default_transaction_read_only=on' "$prod_db" \
    psql -XAt -U psadmin -d psadmin -v ON_ERROR_STOP=1 -c 'SELECT pg_database_size(current_database())')"
[[ "$size" =~ ^[0-9]+$ ]]
docker_root="$(docker info --format '{{.DockerRootDir}}')"
[ -d "$docker_root" ]
free_space="$(df -PB1 "$docker_root" | awk 'END {print $4}')"
# Restored data, indexes/WAL during upgrade, and room for normal service growth.
[ "$free_space" -ge "$((3 * size))" ] || { echo "Insufficient Docker storage for rehearsal."; exit 2; }
echo "Source database size in bytes: $size. Isolated rehearsal checks passed."

work="$(mktemp -d)"
run_name="psadmin-rehearsal-${work##*.}"
network="$run_name"
database="$run_name-db"
cleanup() {
    docker rm -f -v "$database" >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
docker network create --internal "$network" >/dev/null
docker run -d --name "$database" --network "$network" --memory "$db_limit" --cpus 1 \
    -e POSTGRES_DB=rehearsal -e POSTGRES_HOST_AUTH_METHOD=trust "$db_image" >/dev/null
timeout 90 bash -c 'until docker exec "$1" pg_isready -h 127.0.0.1 -U postgres -d rehearsal >/dev/null 2>&1; do sleep 1; done' _ "$database"

# Bound the database dump rate through streaming, with no dump file on the runner.
docker exec -e PGOPTIONS='-c default_transaction_read_only=on -c lock_timeout=5000' "$prod_db" \
    pg_dump -U psadmin -d psadmin -Fc --no-owner --no-acl 2>"$work/dump.log" \
    | docker exec -i "$database" pg_restore -U postgres -d rehearsal --exit-on-error --no-owner --no-acl 2>"$work/restore.log" \
    || { echo "Dump or restore failed. Source database left untouched."; exit 1; }
echo "Fresh snapshot restored in isolated PostgreSQL."

cp -- "$guard_script" "$work/guard.py"
on_copy() {
    docker run --rm --network "$network" --memory "$app_limit" --cpus 1 \
        --user "$(id -u):$(id -g)" --mount "type=bind,src=$work,dst=/proof" \
        -e DB_ENGINE=postgres -e DB_HOST="$database" -e DB_NAME=rehearsal -e DB_USER=postgres -e DB_PASSWORD= \
        -e TENDER_DISCOVERY_BACKGROUND_ENABLED=0 -e TENDER_AUTOPULL_ENABLED=0 -e TENDER_AUTOPULL_WEB_ENABLED=0 \
        -e EIS_DIRECT_INTAKE=0 -e EAT_PULL_ENABLED=0 -e EIS_NETPROBE_ON_START=0 \
        -e MODULBANK_AUTOSYNC_ENABLED=0 -e OASIS_AUTOSYNC_ENABLED=0 "$app_image" "$@"
}
on_copy python /proof/guard.py snapshot /proof/baseline.json
migrate() {
    if ! on_copy python manage.py migrate --noinput >"$work/migration.log" 2>&1; then
        # Report the migration and exception type without logging customer rows.
        sed -nE 's/^  Applying ([a-z_]+[.][a-z_0-9]+).*/Migration: \1/p;s/^([a-zA-Z_.]*Error):.*/Exception: \1/p' "$work/migration.log" | tail -n 12
        return 1
    fi
    grep -E '^  Applying [a-z_]+[.][a-z_0-9]+[.]+ OK$|No migrations to apply' "$work/migration.log"
}
migrate
migrate
on_copy python /proof/guard.py compare /proof/baseline.json
on_copy python manage.py check
echo "Rehearsed candidate SHA: $expected_sha"
