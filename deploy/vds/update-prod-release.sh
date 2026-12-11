#!/usr/bin/env bash
# Follow-up release: retain the live PROD database, never import TEST data.
set -Eeuo pipefail
# Script must be executed from a file; noninteractive Docker commands have no stdin.
exec </dev/null
umask 077
sha="${1:?revision}"
archive="${2:?archive}"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
root="$HOME/psadmin-prod-release"
stage="$root/$sha"
private="$(mktemp -d "$HOME/psadmin-release-private/update-XXXXXXXX")"
mkdir -p "$stage"
test -z "$(ls -A "$stage")"
tar -xzf "$archive" -C "$stage"
rm -f -- "$archive"
exec 8>"$HOME/.psadmin-production-release.lock"
flock -n 8
old_sha="$(docker exec psadmin-web-1 cat /app/.release-sha)"
[[ "$old_sha" =~ ^[0-9a-f]{40}$ ]]
old_compose="$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.config_files" }}' psadmin-web-1)"
case "$old_compose" in "$root"/*/deploy/vds/compose.yml|"$HOME/psadmin/deploy/vds/compose.yml") ;; *) echo 'Unexpected active PROD compose path'; exit 2;; esac
old_dir="$(dirname "$old_compose")"
new_dir="$stage/deploy/vds"
test -f "$old_dir/.env"
test -f "$new_dir/compose.yml"
# Verify the new TEST application is already installed. The final source-only
# change to its old UI assertion does not require a second TEST deployment.
docker exec psadmin-test-test-web-1 python -c 'import os; from pathlib import Path; assert os.getenv("PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED")=="1"; assert os.getenv("TENDER_DISCOVERY_BACKGROUND_ENABLED")=="0"; assert Path("/app/tender_selection/intake_shared_budget.py").is_file()'
docker inspect psadmin-db-1 psadmin-caddy-1 psadmin-source-collector-1 >/dev/null
collector_was_running="$(docker inspect -f '{{.State.Running}}' psadmin-source-collector-1)"
control_dir="$HOME/psadmin-collector-control"
install -d -m 0700 "$control_dir"
if [ ! -f "$control_dir/desired" ]; then
  if [ "$collector_was_running" = true ]; then initial=run; else initial=pause; fi
  printf '%s\n' "$initial" > "$control_dir/desired"
  chmod 0644 "$control_dir/desired"
fi
case "$(cat "$control_dir/desired")" in run|pause) ;; *) echo "Invalid collector control"; exit 2;; esac
# Build a versioned image BEFORE copying any private configuration.
docker build --build-arg INSTALL_MCP=1 --build-arg GIT_SHA="$sha" -t "psadmin-web:release-$sha" -f "$new_dir/Dockerfile" "$stage" >"$private/build.log" 2>&1 || { echo "Build failed; private log: $private/build.log"; exit 1; }
test "$(docker run --rm --entrypoint cat "psadmin-web:release-$sha" /app/.release-sha)" = "$sha"
# Check available storage before taking the live application offline. Keep every valid dump.
latest_dump="$(find "$HOME/psadmin-release-private" -name prod.dump.sha256 -type f -printf '%T@ %h\n' | sort -nr | sed -n '1s/^[^ ]* //p')"
if [ -n "$latest_dump" ]; then
  test -s "$latest_dump/prod.dump"
  dump_bytes="$(stat -c %s "$latest_dump/prod.dump")"
else
  dump_bytes=0
fi
available="$(df -B1 --output=avail "$private" | tail -1 | tr -d ' ')"
required=$((dump_bytes + dump_bytes / 5 + 536870912))
echo "Backup disk preflight: available=$available required=$required bytes"
if [ "$available" -lt "$required" ]; then
  echo "Insufficient disk space for verified backup; PROD left running."
  exit 2
fi
cp -- "$old_dir/.env" "$private/prod.env"
python3 - "$old_dir/.env" "$new_dir/.env" "$sha" <<'PY'
import sys
from pathlib import Path
old,new,sha=sys.argv[1:]
lines=[line for line in Path(old).read_text().splitlines() if line.partition("=")[0]!="PSADMIN_RELEASE_IMAGE_TAG"]
lines.append("PSADMIN_RELEASE_IMAGE_TAG=release-"+sha)
Path(new).write_text("\n".join(lines)+"\n")
Path(new).chmod(0o600)
PY
new() { (cd "$new_dir"; docker compose --env-file .env -f compose.yml --profile direct-discovery "$@"); }
old() { (cd "$old_dir"; docker compose --env-file .env -f compose.yml --profile direct-discovery "$@"); }
offline() { new run --rm -T --no-deps -e TENDER_DISCOVERY_BACKGROUND_ENABLED=0 -e TENDER_AUTOPULL_WEB_ENABLED=0 -e MODULBANK_AUTOSYNC_ENABLED=0 -e OASIS_AUTOSYNC_ENABLED=0 -e EIS_NETPROBE_ON_START=0 -v "$private:/proof" web "$@"; }
new config --quiet
# Fail before touching the live database if the production adapter is not installed or gated.
offline python manage.py shell --no-imports -c 'import mcp; from mysite.external_mcp import _enabled, public_host; assert _enabled() and public_host()=="admin.psodin.ru"; print("PROD MCP gate verified")'
# Verify risk evidence reading in the exact candidate before stopping PROD.
offline python -c 'import os; os.environ.setdefault("DJANGO_SETTINGS_MODULE","mysite.settings"); from django.conf import settings; assert settings.CALCULATION_V2_SOURCE_MEMORY_ENABLED; print("PROD shared document reading enabled")' 
crontab -l > "$private/cron.before"
python3 - "$private/cron.before" "$private/cron.after" "$old_dir" "$new_dir" <<'PY'
import sys
import shlex
from pathlib import Path
before,after,old,new=sys.argv[1:]
lines=Path(before).read_text().splitlines()
counts={"autopull_tick":0,"collect_price_stats":0,"backup.sh":0}
for i,line in enumerate(lines):
    if not line.strip() or line.lstrip().startswith("#"): continue
    for job in counts:
        if job not in line: continue
        script="backup.sh" if job=="backup.sh" else "run.sh"
        paths=[old+"/"+script,"$HOME/psadmin/deploy/vds/"+script]
        match=next((p for p in paths if p in line),None)
        if match is None: raise SystemExit("Unexpected cron path for "+job)
        lines[i]=line.replace(match,new+"/"+script)
        counts[job]+=1
assert all(n==1 for n in counts.values()),counts
lines=[line for line in lines if not line.endswith("# psadmin-collector-control")]
lines.append("* * * * * /usr/bin/python3 "+shlex.quote(new+"/collector_host.py")+" >/dev/null 2>&1 # psadmin-collector-control")
Path(after).write_text("\n".join(lines)+"\n")
PY
# Prevent concurrent scheduled secondary tasks. The existing cron uses flock -n.
exec 9>/tmp/autopull.lock
flock -w 180 9
exec 7>/tmp/price-stats.lock
flock -w 180 7
# A normal follow-up must not silently perform another initial database conversion.
offline python manage.py shell --no-imports -c 'from django.db import connection; from django.db.migrations.executor import MigrationExecutor; e=MigrationExecutor(connection); p={(m.app_label,m.name) for m,back in e.migration_plan(e.loader.graph.leaf_nodes()) if not back}; assert p <= {("orders","0005_personal_default_board"),("tenders","0069_tender_execution_tasks"),("calculator","0016_calculatorsettings_sheet_setup_fee"),("calculator","0015_permanent_estimate_lines"),("calculator","0017_merge_permanent_lines_and_setup_fee"),("cash","0005_bank_sync_scope"),("cash","0006_preserve_cash_transactions"),("core","0005_externalmcpgrant"),("core","0006_externalmcpgrant_optional_expiry"),("core","0007_timeweb_agent_connection_mcp_call"),("core","0008_unify_external_agent_connection"),("core","0009_assistant_control_center"),("core","0010_assistant_tool_controls"),("core","0011_mcp_call_conversation"),("core","0012_assistant_memory"),("finance","0009_preserve_period_expenses"),("finance","0010_protect_financial_history"),("orders","0006_orderline_is_active"),("payroll","0005_preserve_order_records"),("tender_selection","0055_tenderhistory_field_labels"),("tender_selection","0056_tender_restored_at"),("tenders","0070_active_route_step_positions"),("tenders","0071_tenderline_is_active"),("tenders","0072_processdefinition_knowledge_id"),("tenders","0073_chat_engine_control"),("tenders","0074_external_integration_engine_key")},p; print("Compatible migration plan")'
running="$(docker ps --filter label=com.docker.compose.project=psadmin --format '{{.Names}}')"
if printf '%s\n' "$running" | grep -vE '^(psadmin-web-1|psadmin-db-1|psadmin-caddy-1|psadmin-source-collector-1)$' | grep -q .; then
  echo 'Unexpected running PROD service; no changes applied'; exit 2
fi
test_was_running="$(docker inspect -f '{{.State.Running}}' psadmin-test-test-web-1)"
old_has_shared="$(docker exec psadmin-web-1 python -c 'from pathlib import Path; print(int(Path("/app/tender_selection/intake_shared_budget.py").is_file()))')"
changed=0
cron_changed=0
gate_activated=0
rollback() {
  rc=$?
  trap - ERR
  set +e
  echo "Release stopped (code $rc). Private backup: $private"
  if [ "$changed" = 1 ]; then
    new stop web source-collector
    if [ "$gate_activated" = 1 ] && [ "$old_has_shared" = 0 ]; then
      offline python -c 'import os,sqlite3; from pathlib import Path; p=Path(os.environ["PSADMIN_SHARED_INTAKE_QUOTA_DIR"])/"eis-budget-v1.sqlite3"; c=sqlite3.connect(p); c.execute("UPDATE state SET ready=0 WHERE id=1"); c.commit()'
    fi
    if [ "$cron_changed" = 1 ]; then crontab "$private/cron.before"; fi
    old up -d --no-deps --no-build --force-recreate --wait web
    if [ "$collector_was_running" = true ]; then
      old up -d --no-deps --no-build --force-recreate source-collector
    else
      old up --no-start --no-deps --no-build --force-recreate source-collector
    fi
    if [ "$test_was_running" = true ]; then docker start psadmin-test-test-web-1; fi
    echo "Previous application restarted. The live DB and verified backup are retained."
  fi
  exit "$rc"
}
trap rollback ERR
changed=1
if [ "$test_was_running" = true ]; then docker stop psadmin-test-test-web-1 >/dev/null; fi
docker stop --time 120 psadmin-source-collector-1 >/dev/null
docker stop psadmin-web-1 >/dev/null
# Full current PostgreSQL dump; never restore an older copy over current records.
docker exec psadmin-db-1 pg_dump -U psadmin -d psadmin -Fc --no-owner --no-acl > "$private/prod.dump"
test -s "$private/prod.dump"
docker exec -i psadmin-db-1 pg_restore --list < "$private/prod.dump" > "$private/prod.dump.list"
test -s "$private/prod.dump.list"
sha256sum "$private/prod.dump" > "$private/prod.dump.sha256"
echo "Verified fresh PROD backup: $private/prod.dump"
offline python scripts/verify_release_financial_data.py snapshot /proof/baseline.json
docker exec psadmin-db-1 psql -XAt -U psadmin -d psadmin -v ON_ERROR_STOP=1 -c 'SELECT id FROM tenders_workboardcard ORDER BY id' > "$private/cards.before"
offline python manage.py migrate --noinput
offline python manage.py migrate --check
offline python scripts/verify_release_financial_data.py compare /proof/baseline.json
docker exec psadmin-db-1 psql -XAt -U psadmin -d psadmin -v ON_ERROR_STOP=1 -c 'SELECT id FROM tenders_workboardcard ORDER BY id' > "$private/cards.after"
cmp "$private/cards.before" "$private/cards.after"
# Owner-approved initial instructions: only create an absent profile after verifying
# the old data. Never overwrite a saved profile or touch the connection credentials.
offline python manage.py shell --no-imports -c 'from mysite.external_mcp import _enabled, public_host; assert _enabled() and public_host()=="admin.psodin.ru"; from core.assistant_initial_settings import initialize_timeweb_luna; print("Assistant profile:", initialize_timeweb_luna())'
# Enable the shared ledger only while all former consumers are stopped.
gate_activated=1
new run --rm -T --no-deps -e TENDER_DISCOVERY_BACKGROUND_ENABLED=1 -e MODULBANK_AUTOSYNC_ENABLED=0 -e OASIS_AUTOSYNC_ENABLED=0 web python manage.py shell --no-imports -c 'exec(open("scripts/activate_shared_intake_budget.py").read())'
new run --rm -T --no-deps -e MODULBANK_AUTOSYNC_ENABLED=0 -e OASIS_AUTOSYNC_ENABLED=0 web python scripts/verify_source_cutover.py
crontab "$private/cron.after"
cron_changed=1
new up -d --no-deps --no-build --force-recreate --wait web
test "$(docker exec psadmin-web-1 cat /app/.release-sha)" = "$sha"
docker exec psadmin-web-1 python -c 'import os; os.environ.setdefault("DJANGO_SETTINGS_MODULE","mysite.settings"); from django.conf import settings; assert settings.CALCULATION_V2_SOURCE_MEMORY_ENABLED; print("Verified live PROD shared document reading")'
# A release never silently resumes a paused collector. Recreate only the
# existing service with the new release image, then reconcile the saved switch.
new up --no-start --no-deps --no-build --force-recreate source-collector
test "$(docker inspect -f '{{.Image}}' psadmin-source-collector-1)" = "$(docker inspect -f '{{.Image}}' psadmin-web-1)"
python3 - "$new_dir" "$control_dir" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from collector_host import reconcile
from tender_selection.collector_control_state import snapshot
path=Path(sys.argv[2])
reconcile(path)
result=snapshot(path)
assert result["available"] and result["actual"] == ("running" if result["enabled"] else "stopped"), result
print("Collector lifecycle verified:",result["actual"])
PY
curl --fail --silent --show-error --location --max-time 25 https://admin.psodin.ru/ >/dev/null
# A public endpoint must be closed without its own explicit managed bearer.
test "$(curl --silent --show-error --max-time 20 -o /dev/null -w '%{http_code}' -X POST https://admin.psodin.ru/mcp/business -H 'Content-Type: application/json' -d '{}')" = 401

# PROD has reopened; never restore a stale DB over new writes.
trap - ERR
if [ "$test_was_running" = true ]; then docker start psadmin-test-test-web-1 >/dev/null; fi
docker exec psadmin-test-test-web-1 python manage.py shell --no-imports -c 'from tender_selection.intake_shared_budget import ready; assert ready(); print("TEST shares the active PROD limit")'
docker ps --format '{{.Names}} {{.Status}}'
docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}'
echo "PROD_VERIFIED $sha; existing PROD DB retained, shared EIS quota enabled."
# Explicit first skill initialization, after the release is healthy. Failure must not roll back PROD.
if ! docker exec psadmin-web-1 python manage.py shell --no-imports -c 'from core.assistant_first_skill import publish_first_skill; print("FIRST_SKILL:", publish_first_skill())'; then
  echo "FIRST_SKILL: execution not confirmed; inspect before any retry."
fi
