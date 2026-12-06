"""Move existing TEST source access to the released PROD code and start its collector."""
import hmac
import json
import os
from pathlib import Path
import subprocess
import tempfile


SHA = "2525ffa9a4e29d72c927d131ffd9f69cb32f46ce"
STAGE = Path.home() / "psadmin-prod-release" / SHA / "deploy/vds"
COMPOSE = STAGE / "compose.yml"


def docker(*args, input=None):
    return subprocess.run(["docker", *args], input=input, check=True,
                          text=True, capture_output=True).stdout


def environment(name):
    item = json.loads(docker("inspect", name))[0]
    return dict(value.split("=", 1) for value in item["Config"]["Env"] if "=" in value)


def running(name):
    return json.loads(docker("inspect", name))[0]["State"]["Running"]


def main():
    if docker("exec", "psadmin-web-1", "cat", "/app/.release-sha").strip() != SHA:
        raise SystemExit("PROD is not running the verified TEST release.")
    if running("psadmin-discovery-collector-1"):
        raise SystemExit("The old PROD collector must be stopped before source activation.")
    running_names = docker("ps", "--format", "{{.Names}}")
    for name in running_names.splitlines():
        if name.startswith("psadmin-") and "test" in name and "collector" in name:
            docker("stop", name)
    prod_env = environment("psadmin-web-1")
    test_env = environment("psadmin-test-test-web-1")
    if not all(test_env.get(key) for key in ("EAT_API_TOKEN", "EAT_EXT_SYSTEM", "EIS_TOKEN")):
        raise SystemExit("TEST source access is incomplete.")
    if not hmac.compare_digest(prod_env.get("EIS_TOKEN", ""), test_env["EIS_TOKEN"]):
        raise SystemExit("PROD and TEST EIS access differs. Review before activating.")
    path = STAGE / ".env"
    existing = path.read_text()
    backup = Path(tempfile.mkdtemp(prefix="source-config-", dir=Path.home() / "psadmin-release-private"))
    (backup / "prod.env").write_text(existing)
    os.chmod(backup / "prod.env", 0o600)
    additions = {
        "EAT_API_TOKEN": test_env["EAT_API_TOKEN"],
        "EAT_EXT_SYSTEM": test_env["EAT_EXT_SYSTEM"],
    }
    lines = [line for line in existing.splitlines()
             if line.partition("=")[0] not in additions]
    lines += [key + "=" + json.dumps(value) for key, value in additions.items()]
    temporary = path.with_suffix(".source-tmp")
    with temporary.open("w") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write("\n".join(lines) + "\n")
    os.replace(temporary, path)
    os.chmod(path, 0o600)
    print("PROD source access configured; previous settings kept privately.")

    subprocess.run(["docker", "compose", "-f", str(COMPOSE), "config", "--quiet"], check=True)
    subprocess.run(["docker", "compose", "-f", str(COMPOSE), "up", "-d", "--no-deps",
                    "--force-recreate", "--wait", "web"], check=True)
    activation = '''
import os
from django.utils import timezone
from tender_selection.eis_intake_views import IntakeForm
from tender_selection.models import EisIntakeSettings
cfg=EisIntakeSettings.objects.get(pk=1)
assert set(cfg.scope.get("sources",[]))=={"eis","eat"}
form=IntakeForm({**cfg.scope,**cfg.rules,"okpd2":", ".join(cfg.rules.get("okpd2",[]))})
assert form.is_valid(), "Invalid source settings"
assert all(os.getenv(key) for key in ("EIS_TOKEN","EAT_API_TOKEN","EAT_EXT_SYSTEM"))
cfg.controller={**cfg.controller,"activation_verified":True,
                "authorized_sources":{"eis":True,"eat":True}}
cfg.enabled=True
cfg.started_at=cfg.started_at or timezone.now()
cfg.save(update_fields=["controller","enabled","started_at"])
print("Both PROD sources authorized for the released collector.")
'''
    result = docker("exec", "psadmin-web-1", "python", "manage.py", "shell",
                    "--no-imports", "-c", activation)
    print(result.strip().splitlines()[-1])
    print(docker("exec", "psadmin-web-1", "python", "scripts/verify_source_cutover.py").strip())
    subprocess.run(["docker", "compose", "-f", str(COMPOSE), "--profile", "direct-discovery",
                    "up", "-d", "--no-deps", "source-collector"], check=True)
    if not running("psadmin-source-collector-1"):
        raise SystemExit("The PROD source collector stopped after launch.")
    print("One PROD source collector is running.")


if __name__ == "__main__":
    main()
