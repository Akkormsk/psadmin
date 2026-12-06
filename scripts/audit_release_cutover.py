"""Read-only host observations for a production cutover. Never log secrets."""
from collections import Counter
from pathlib import Path
import datetime
import hmac
import json
import subprocess


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


def environment(container):
    return dict(item.split("=", 1) for item in container["Config"]["Env"] if "=" in item)


def credentials(path):
    allowed = {"EIS_TOKEN", "EAT_API_TOKEN", "EAT_EXT_SYSTEM"}
    result = {}
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        key = key.removeprefix("export ").strip()
        if separator and key in allowed:
            result[key] = value.strip().strip('"').strip("'")
    return result


def present(values):
    return {name: bool(values.get(name)) for name in ("EIS_TOKEN", "EAT_API_TOKEN", "EAT_EXT_SYSTEM")}


prod, test = json.loads(docker("inspect", "psadmin-web-1", "psadmin-test-test-web-1"))
prod_env = environment(prod)
test_env = environment(test)
print("PROD database connection shape:", json.dumps({
    "host": prod_env.get("DB_HOST"),
    "port": prod_env.get("DB_PORT"),
    "user_present": bool(prod_env.get("DB_USER")),
    "password_present": bool(prod_env.get("DB_PASSWORD")),
}, sort_keys=True))
prod_file = credentials(Path.home() / "psadmin/deploy/vds/.env")
print("Source credential presence:", json.dumps({
    "prod_running": present(prod_env),
    "prod_config": present(prod_file),
    "test_running": present(test_env),
    "same_token": {
        name: hmac.compare_digest(prod_file[name], test_env[name]) if prod_file.get(name) and test_env.get(name) else None
        for name in ("EIS_TOKEN", "EAT_API_TOKEN")
    },
}, sort_keys=True))
for item in json.loads(docker("inspect", "psadmin-web-1", "psadmin-discovery-collector-1", "psadmin-db-1", "psadmin-caddy-1")):
    mounts = [{"kind": m["Type"], "destination": m["Destination"], "volume": m.get("Name")}
              for m in item["Mounts"]]
    print("Mounts:", item["Name"].lstrip("/"), json.dumps(mounts, sort_keys=True))
for item in json.loads(docker("inspect", "psadmin-discovery-collector-1", "psadmin-source-collector-1")):
    print("Collector status:", item["Name"].lstrip("/"),
          json.dumps({"status": item["State"]["Status"], "restarts": item["RestartCount"]}))
running = docker("ps", "--format", "{{.Names}}").splitlines()
print("Running TEST collectors:", sum(name.startswith("psadmin-") and "test" in name and "collector" in name
                                       for name in running))

# Only report top-level areas, never individual paths or filenames.
changes = Counter()
for row in docker("diff", "psadmin-web-1").splitlines():
    _, _, path = row.partition(" ")
    path = Path(path)
    if path.parts[1:2]:
        depth = 3 if path.parts[1] == "app" else 2
        changes[str(Path(*path.parts[:depth]))] += 1
print("Modified web container areas:", json.dumps(changes, sort_keys=True))
backups = list((Path.home() / "backups").glob("psadmin-*.dump"))
if backups:
    backup = max(backups, key=lambda item: item.stat().st_mtime).stat()
    print("Newest local backup:", datetime.datetime.fromtimestamp(backup.st_mtime, datetime.timezone.utc).isoformat(),
          "bytes", backup.st_size)
schedule = subprocess.run(["crontab", "-l"], check=False, capture_output=True, text=True)
for name in ("backup.sh", "autopull_tick", "collect_price_stats", "collect_eis", "collect_discovery"):
    print("Scheduled", name, sum(name in line for line in schedule.stdout.splitlines()
                                 if line.strip() and not line.lstrip().startswith("#")))

filter_probe = """
import json
from tender_selection.models import FilterSettings
cfg = FilterSettings.objects.filter(pk=1).first()
if cfg is None:
    print(json.dumps(dict(configured=False, laws=["fz44"])))
else:
    primary = getattr(cfg, "primary_filters", {}) or {}
    print(json.dumps(dict(
        configured=True,
        laws=cfg.laws or ["fz44"],
        primary_groups=sorted(key for key, value in primary.items() if value),
        has_include_words=bool(cfg.include_words),
        has_exclude_words=bool(cfg.exclude_words),
        region_count=len(cfg.regions),
        okpd2_count=len(cfg.okpd2_codes),
        window_days=cfg.window_days,
    )))
"""
result = docker("exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
                "psadmin-web-1", "python", "manage.py", "shell", "--no-imports", "-c", filter_probe)
print("PROD filter shape:", result.strip().splitlines()[-1])

source_probe = """
import json
from django.db.models import Count
from tender_selection.models import EisIntakeSettings, EisCollectionCell
cfg = EisIntakeSettings.objects.get(pk=1)
providers = cfg.controller.get("providers", {})
print(json.dumps(dict(
    enabled=cfg.enabled,
    sources=cfg.scope.get("sources", []),
    activation_verified=bool(cfg.controller.get("activation_verified")),
    authorized_sources=cfg.controller.get("authorized_sources", {}),
    faulted_sources=sorted(cfg.controller.get("source_faults", {})),
    providers={name: dict(last_result_at=(state.get("last_result") or {}).get("at"),
                          waiting=bool((state.get("last_result") or {}).get("waiting")),
                          result_error=bool((state.get("last_result") or {}).get("error")),
                          runtime_error=bool(state.get("runtime_error")))
               for name, state in providers.items()},
    queue=list(EisCollectionCell.objects.values("source", "state").annotate(count=Count("id"))),
)))
"""
result = docker("exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
                "psadmin-web-1", "python", "manage.py", "shell", "--no-imports", "-c", source_probe)
print("PROD intake status:", result.strip().splitlines()[-1])
secondary_log = Path.home() / "psadmin-release-private/secondary-once.log"
if secondary_log.exists():
    lines = secondary_log.read_text(errors="replace").splitlines()
    print("PROD secondary cycle summary:", json.dumps({
        "log_lines": len(lines),
        "reported_jobs": sorted({key for key in (
            "notifications", "docs", "outcomes", "протоколы", "сроки", "уборка")
            if any("autopull: " + key in line for line in lines)}),
        "exception_reports": sum(" failed" in line or "Traceback" in line for line in lines),
    }, ensure_ascii=False))
