"""Remove only the dedicated TEST Hermes runtime; keep DB history and compact native history."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import time
from datetime import datetime, timezone

ROOT = Path("/home/deploy")
APP = ROOT / "psadmin-test"
PROFILE = ROOT / "psadmin-test-hermes-profile"
ENV = ROOT / "psadmin-test.env"
AGENT = "psadmin-test-hermes"
IMAGE = "nousresearch/hermes-agent@sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b"
WEB = "psadmin-test-test-web-1"
os.umask(0o077)


def run(args, *, data=None, check=True, timeout=180):
    reply = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if check and reply.returncode:
        raise RuntimeError("TEST retirement step failed: " + " ".join(args[:2]))
    return reply


def main():
    if os.getuid() == 0 or Path.cwd() != APP / "deploy/vds":
        raise RuntimeError("TEST deploy user/release required")
    run(["docker", "exec", "-i", WEB, "python", "-"], data="""import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','mysite.settings')
import django; django.setup()
from django.conf import settings
from django.db import transaction
from tenders.models import OwnerInteraction, ChatEngineControl
assert settings.DATABASES['default']['HOST'] == 'test-db'
assert os.environ.get('PSADMIN_LOCAL_HERMES_RETIRED') == '1'
with transaction.atomic():
    control, _ = ChatEngineControl.objects.select_for_update().get_or_create(pk=1)
    assert not control.busy_token, 'Active chat operation'
    assert not OwnerInteraction.objects.filter(engine_key='hermes',context__kind='assistant_conversation',context__hermes_turn__state__in=['running','unknown']).exists(), 'Reconcile Hermes turns first'
    control.mode='legacy'
    control.save(update_fields=['mode'])
""")
    inspected = run(["docker", "container", "inspect", AGENT], check=False)
    if inspected.returncode == 0:
        item = json.loads(inspected.stdout)[0]
        if (item["Name"] != "/" + AGENT or item["Config"]["Image"] != IMAGE
                or not any(m["Type"] == "bind" and m["Source"] == str(PROFILE) for m in item["Mounts"])):
            raise RuntimeError("Unexpected container; refusing removal")
        run(["docker", "rm", "-f", "-v", AGENT])
    elif "No such container" not in inspected.stderr and "No such object" not in inspected.stderr:
        raise RuntimeError("Cannot verify container absence")
    if PROFILE.is_symlink():
        raise RuntimeError("Unexpected profile link")
    if PROFILE.is_dir():
        # PSADMIN conversation records remain in TEST DB. Preserve native session
        # history and telemetry, not runtime config, caches or provider keys.
        history = [p for p in PROFILE.iterdir() if not p.is_symlink() and
                   (p.name in {"logs", "sessions", "history", "state.db", "state.db-wal",
                               "state.db-shm", "sessions.db", "sessions.db-wal", "sessions.db-shm"})]
        if history:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            archive = ROOT / ("psadmin-test-hermes-history-" + stamp + ".tar.gz")
            with tarfile.open(archive, "x:gz", dereference=False) as tar:
                for path in history:
                    tar.add(path, arcname=path.name)
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar:
                    if member.isfile():
                        with tar.extractfile(member) as handle:
                            while handle.read(1024 * 1024):
                                pass
            archive.chmod(0o600)
        shutil.rmtree(PROFILE)
    lines = ENV.read_text().splitlines()
    kept = [line for line in lines if not line.startswith(("PSADMIN_HERMES_", "PSADMIN_AGENT_MODE="))]
    kept.append("PSADMIN_AGENT_MODE=legacy")
    content = "\n".join(kept) + "\n"
    if content != ENV.read_text():
        temp = ENV.with_name(ENV.name + ".retire-tmp")
        with temp.open("x") as handle:
            handle.write(content)
        temp.replace(ENV)
        run(["docker", "compose", "-f", str(APP / "deploy/vds/compose.test.yml"),
             "up", "-d", "--no-deps", "--force-recreate", "test-web"])
        for _ in range(45):
            if run(["docker", "inspect", "-f", "{{.State.Health.Status}}", WEB]).stdout.strip() == "healthy":
                break
            time.sleep(2)
        else:
            raise RuntimeError("TEST web health not restored")
    image = run(["docker", "image", "inspect", IMAGE], check=False)
    if image.returncode == 0:
        # Do not force deletion if another container or reference uses this image.
        run(["docker", "image", "rm", IMAGE])
    elif "No such image" not in image.stderr and "No such object" not in image.stderr:
        raise RuntimeError("Cannot verify image absence")
    print("LOCAL_HERMES_RETIRED: TEST DB history retained; dedicated runtime removed", flush=True)


if __name__ == "__main__":
    main()
