#!/usr/bin/env bash
# Run on VDS only after the exact TEST image and private filter snapshot are staged.
set -eEuo pipefail
umask 077

sha="${1:?Exact TEST SHA required}"
filters_dir="${2:?Private filter snapshot directory required}"
board_name="${3:?Execution board name required}"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
case "$filters_dir" in
    "$HOME"/psadmin-release-private/filters/*) ;;
    *) echo 'Filter snapshot is outside the private release directory.' >&2; exit 2 ;;
esac
stage="$HOME/psadmin-prod-release/$sha"
image="psadmin-web:staged-$sha"
prod_compose="$HOME/psadmin/deploy/vds/compose.yml"
new_compose="$stage/deploy/vds/compose.yml"
prod_env="$HOME/psadmin/deploy/vds/.env"
new_env="$stage/deploy/vds/.env"
private="$(mktemp -d "$HOME/psadmin-release-private/release-XXXXXXXX")"
release_id="${private##*/release-}"
release_id="${release_id,,}"
candidate="psadmin_next_$release_id"
previous="psadmin_previous_$release_id"
switched=0
opened=0

[ -f "$filters_dir/prod-legacy.json" ] && [ -f "$filters_dir/test-intake.json" ]
[ -f "$new_compose" ] && [ -f "$prod_env" ]
[ "$(docker run --rm --entrypoint cat "$image" /app/.release-sha)" = "$sha" ]
[ "$(docker exec psadmin-test-test-web-1 sed -n 's/^sha=//p' /app/.twin-version)" = "$sha" ]
docker inspect psadmin-web-1 psadmin-caddy-1 psadmin-discovery-collector-1 psadmin-db-1 >/dev/null
docker network inspect psadmin_default >/dev/null
[ -z "$(docker ps --filter label=com.docker.compose.project=psadmin --format '{{.Names}}' |
    awk '$0!="psadmin-web-1" && $0!="psadmin-caddy-1" && $0!="psadmin-discovery-collector-1" && $0!="psadmin-db-1"')" ]

old_image="$(docker inspect -f '{{.Image}}' psadmin-web-1)"
database_size="$(docker exec psadmin-db-1 psql -XAt -U psadmin -d psadmin -v ON_ERROR_STOP=1 -c 'SELECT pg_database_size(current_database())')"
docker_root="$(docker info --format '{{.DockerRootDir}}')"
free_space="$(df -PB1 "$docker_root" | awk 'END {print $4}')"
[[ "$database_size" =~ ^[0-9]+$ && "$free_space" =~ ^[0-9]+$ ]]
[ "$free_space" -ge "$((3 * database_size))" ] || { echo 'Insufficient disk space for the fresh release copy.' >&2; exit 2; }
docker tag "$old_image" "psadmin-web:rollback-$sha"
python3 - "$private/runtime.env" <<'PY'
import json,os,subprocess,sys
container=json.loads(subprocess.check_output(["docker","inspect","psadmin-web-1"]))[0]
values=container["Config"]["Env"]
if any("\n" in value or "\r" in value for value in values):
    raise SystemExit("A running environment value cannot be passed safely.")
with open(sys.argv[1],"x") as output:
    os.fchmod(output.fileno(),0o600)
    output.write("\n".join(values)+"\n")
PY
cp -- "$prod_env" "$private/prod.env"
cp -- "$filters_dir/prod-legacy.json" "$private/prod-legacy.json"
cp -- "$filters_dir/test-intake.json" "$private/test-intake.json"
cp -- "${4:?Filter import script required}" "$private/apply_filters.py"
cp -- "${5:?Board import script required}" "$private/boards.py"
cp -- "$prod_env" "$new_env"
python3 - "$new_env" <<'PY'
import os,sys
from pathlib import Path
path=Path(sys.argv[1])
lines=[line for line in path.read_text().splitlines()
       if not line.startswith(("EIS_DIRECT_INTAKE=","EAT_PULL_ENABLED=","TENDER_AUTOPULL_ENABLED="))]
lines.extend(("EIS_DIRECT_INTAKE=1","EAT_PULL_ENABLED=0","TENDER_AUTOPULL_ENABLED=0"))
with path.open("w") as output:
    os.fchmod(output.fileno(),0o600)
    output.write("\n".join(lines)+"\n")
PY

app() {
    docker run --rm --network psadmin_default --env-file "$private/runtime.env" \
        -e DB_HOST=db -e DB_PORT=5432 -e DB_NAME="$1" -e DB_MAINTENANCE_NAME=postgres \
        -e TENDER_DISCOVERY_BACKGROUND_ENABLED=0 -e TENDER_AUTOPULL_WEB_ENABLED=0 \
        -e EIS_NETPROBE_ON_START=0 -e MODULBANK_AUTOSYNC_ENABLED=0 \
        -e OASIS_AUTOSYNC_ENABLED=0 -v "$private:/proof" "$image" "${@:2}"
}
db_sql() {
    docker exec psadmin-db-1 psql -XAt -U psadmin -d postgres -v ON_ERROR_STOP=1 -c "$1"
}
rollback() {
    [ "$opened" = 0 ] || return
    echo 'Release failed before opening PROD. Restoring previous service.' >&2
    docker stop psadmin-web-1 >/dev/null 2>&1 || true
    if [ "$switched" = 1 ]; then
        app psadmin python /app/scripts/swap_release_database.py \
            --active psadmin --staged "$previous" --retain "$candidate" \
            --expected-active-oid "$new_oid" --expected-staged-oid "$old_oid" || true
    else
        db_sql "DROP DATABASE IF EXISTS $candidate" >/dev/null 2>&1 || true
    fi
    docker tag "psadmin-web:rollback-$sha" psadmin-web:latest
    docker compose -f "$prod_compose" up -d --no-deps web caddy || true
    docker start psadmin-discovery-collector-1 >/dev/null 2>&1 || true
}
app psadmin python -c 'import os,psycopg; psycopg.connect(host=os.environ["DB_HOST"],port=os.environ["DB_PORT"],dbname=os.environ["DB_NAME"],user=os.environ["DB_USER"],password=os.environ["DB_PASSWORD"]).close()'
trap rollback ERR
trap 'rollback; exit 130' INT TERM

# Freeze all known production writers before taking the final database copy.
docker stop psadmin-caddy-1 psadmin-discovery-collector-1 psadmin-web-1 >/dev/null
docker exec psadmin-db-1 pg_dump -U psadmin -d psadmin -Fc --no-owner --no-acl > "$private/prod.dump"
db_sql "CREATE DATABASE $candidate OWNER psadmin"
docker exec -i psadmin-db-1 pg_restore -U psadmin -d "$candidate" \
    --exit-on-error --no-owner --no-acl < "$private/prod.dump"

app psadmin python /app/scripts/verify_release_financial_data.py snapshot /proof/baseline.json
app "$candidate" python /app/scripts/verify_release_financial_data.py compare /proof/baseline.json
app "$candidate" python manage.py migrate --noinput
app "$candidate" python manage.py migrate --check
app "$candidate" python /proof/apply_filters.py /proof/test-intake.json
app "$candidate" python /app/scripts/verify_release_financial_data.py compare /proof/baseline.json
docker exec -i -e PGOPTIONS='-c default_transaction_read_only=on' psadmin-test-test-web-1 \
    python - export < "$stage/scripts/rehearse_release_boards.py" > "$private/boards.json"
app "$candidate" env PSADMIN_RELEASE_BOARD_IMPORT=1 python /proof/boards.py apply \
    --snapshot /proof/boards.json --execution-board "$board_name"
app "$candidate" python /app/scripts/verify_release_financial_data.py compare /proof/baseline.json
old_oid="$(db_sql "SELECT oid FROM pg_database WHERE datname='psadmin'")"
new_oid="$(db_sql "SELECT oid FROM pg_database WHERE datname='$candidate'")"
app psadmin python /app/scripts/swap_release_database.py \
    --active psadmin --staged "$candidate" --retain "$previous" \
    --expected-active-oid "$old_oid" --expected-staged-oid "$new_oid"
switched=1
app psadmin python /app/scripts/verify_release_financial_data.py compare /proof/baseline.json
docker tag "$image" psadmin-web:latest
install -d -m 0700 "$HOME/psadmin-collector-control"
docker compose -f "$new_compose" up -d --no-deps --wait web
[ "$(docker exec psadmin-web-1 cat /app/.release-sha)" = "$sha" ]
docker compose -f "$new_compose" up -d --no-deps caddy
opened=1
trap - ERR
printf 'PROD opened at %s. Previous database retained as %s. Backup directory: %s\n' "$sha" "$previous" "$private"
