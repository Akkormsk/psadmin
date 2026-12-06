#!/usr/bin/env bash
# VDS rehearsal. The only access to the live database is SELECT and pg_dump.
# No bind mounts, credentials or networking from the live application are shared.
set -euo pipefail
umask 077

expected_sha="${1:?Expected deployed TEST SHA required}"
guard_script="${2:?Preservation check script required}"
board_script="${3:-}"
board_arg="${4:-}"
swap_script="${5:-}"
filters_script="${6:-}"
filters_arg="${7:-}"
[[ "$expected_sha" =~ ^[0-9a-f]{40}$ ]]
[ -f "$guard_script" ]
actual_sha="$(docker exec psadmin-test-test-web-1 cat /app/.twin-version | sed -n 's/^sha=//p')"
[ "$actual_sha" = "$expected_sha" ] || { echo "TEST image has a different SHA."; exit 2; }

prod_db="$(docker ps -q --filter label=com.docker.compose.project=psadmin --filter label=com.docker.compose.service=db)"
[[ "$prod_db" =~ ^[0-9a-f]+$ ]] || { echo "Expected exactly one running PROD database."; exit 2; }
app_image="$(docker inspect -f '{{.Image}}' psadmin-test-test-web-1)"
db_image="$(docker inspect -f '{{.Image}}' "$prod_db")"
live_db_cap="$(docker inspect -f '{{.HostConfig.Memory}}' psadmin-test-test-db-1)"
live_app_cap="$(docker inspect -f '{{.HostConfig.Memory}}' psadmin-test-test-web-1)"
available_memory="$(awk '/^MemAvailable:/ {printf "%.0f", $2*1024}' /proc/meminfo)"
# This copy has no web server or users. Its two containers get at most half
# of currently available memory and each stays below the normal TEST cap.
budget="$((available_memory / 2))"
if [ "$live_db_cap" -eq 0 ]; then live_db_cap="$budget"; fi
if [ "$live_app_cap" -eq 0 ]; then live_app_cap="$budget"; fi
db_limit="$((budget / 2 < live_db_cap ? budget / 2 : live_db_cap))"
app_limit="$((budget - db_limit < live_app_cap ? budget - db_limit : live_app_cap))"
[[ "$db_limit" -gt 0 && "$app_limit" -gt 0 ]]
# Limit PostgreSQL's biggest allocations proportionally inside its smaller cgroup.
db_buffers_kb="$((db_limit / (4 * 1024)))"
printf 'Rehearsal limits: database %s MiB, application %s MiB.
' "$((db_limit / 1048576))" "$((app_limit / 1048576))"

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
    -e POSTGRES_DB=rehearsal -e POSTGRES_HOST_AUTH_METHOD=trust "$db_image" \
    postgres -c "shared_buffers=${db_buffers_kb}kB" -c "maintenance_work_mem=${db_buffers_kb}kB" >/dev/null
timeout 90 bash -c 'until docker exec "$1" pg_isready -h 127.0.0.1 -U postgres -d rehearsal >/dev/null 2>&1; do sleep 1; done' _ "$database"

# Stream straight into the private copy, with no dump file on the runner.
docker exec -e PGOPTIONS='-c default_transaction_read_only=on -c lock_timeout=5000' "$prod_db" \
    pg_dump -U psadmin -d psadmin -Fc --no-owner --no-acl 2>"$work/dump.log" \
    | docker exec -i "$database" pg_restore -U postgres -d rehearsal --exit-on-error --no-owner --no-acl 2>"$work/restore.log" \
    || { echo "Dump or restore failed. Source database left untouched."; exit 1; }
echo "Fresh snapshot restored in isolated PostgreSQL."

cp -- "$guard_script" "$work/guard.py"
app_db=rehearsal
on_copy() {
    docker run --rm --network "$network" --memory "$app_limit" --cpus 1 \
        --user "$(id -u):$(id -g)" --mount "type=bind,src=$work,dst=/proof" \
        -e DB_ENGINE=postgres -e DB_HOST="$database" -e DB_NAME="$app_db" -e DB_MAINTENANCE_NAME=postgres -e DB_USER=postgres -e DB_PASSWORD= \
        -e TENDER_DISCOVERY_BACKGROUND_ENABLED=0 -e TENDER_AUTOPULL_ENABLED=0 -e TENDER_AUTOPULL_WEB_ENABLED=0 \
        -e EIS_DIRECT_INTAKE=0 -e EAT_PULL_ENABLED=0 -e EIS_NETPROBE_ON_START=0 \
        -e MODULBANK_AUTOSYNC_ENABLED=0 -e OASIS_AUTOSYNC_ENABLED=0 "$app_image" "$@"
}
on_copy python /proof/guard.py snapshot /proof/baseline.json
if [ -n "$swap_script" ]; then
    cp -- "$swap_script" "$work/swap.py"
    docker exec "$database" createdb -U postgres -T rehearsal rehearsal_candidate
    app_db=rehearsal_candidate
fi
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
if [ -n "$filters_arg" ]; then
    filters_dir="$(printf '%s' "$filters_arg" | base64 -d)"
    case "$filters_dir" in
        "$HOME"/psadmin-release-private/filters/*) ;;
        *) echo "Filter snapshot is outside the private release directory." >&2; exit 2 ;;
    esac
    [ -f "$filters_dir/prod-legacy.json" ] && [ -f "$filters_dir/test-intake.json" ]
    cp -- "$filters_script" "$work/filters.py"
    cp -- "$filters_dir/test-intake.json" "$work/test-intake.json"
    on_copy python /proof/filters.py /proof/test-intake.json
    on_copy python /proof/filters.py /proof/test-intake.json
    on_copy python /proof/guard.py compare /proof/baseline.json
fi
if [ -n "$board_arg" ]; then
    execution_board="$(printf '%s' "$board_arg" | base64 -d)"
    test_sha="$(docker exec psadmin-test-test-web-1 cat /app/.twin-version | sed -n 's/^sha=//p')"
    [ "$test_sha" = "$expected_sha" ] || { echo "TEST changed during board rehearsal."; exit 2; }
    cp -- "$board_script" "$work/boards.py"
    docker exec -i -e PGOPTIONS='-c default_transaction_read_only=on' psadmin-test-test-web-1 \
        python - export < "$board_script" > "$work/boards.json"
    on_copy python /proof/boards.py apply --snapshot /proof/boards.json --execution-board "$execution_board"
    on_copy python /proof/boards.py apply --snapshot /proof/boards.json --execution-board "$execution_board"
    on_copy python /proof/guard.py compare /proof/baseline.json
fi
if [ -n "$swap_script" ]; then
    oid() {
        docker exec "$database" psql -XAt -U postgres -d postgres -v ON_ERROR_STOP=1 -c \
            "SELECT oid FROM pg_database WHERE datname='$1'"
    }
    old_oid="$(oid rehearsal)"
    new_oid="$(oid rehearsal_candidate)"
    on_copy python /proof/swap.py --active rehearsal --staged rehearsal_candidate --retain rehearsal_previous \
        --expected-active-oid "$old_oid" --expected-staged-oid "$new_oid"
    app_db=rehearsal
    on_copy python manage.py migrate --check
    on_copy python /proof/guard.py compare /proof/baseline.json
    on_copy python /proof/swap.py --active rehearsal --staged rehearsal_previous --retain rehearsal_candidate \
        --expected-active-oid "$new_oid" --expected-staged-oid "$old_oid"
    on_copy python /proof/guard.py compare /proof/baseline.json
    echo "The retained original was restored as the live alias on the isolated database."
fi
echo "Rehearsed candidate SHA: $expected_sha"
