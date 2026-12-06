"""Save the old PROD filters and current TEST intake settings on the VDS."""
import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile


def read_settings(container, model, fields):
    source = (
        "import json\n"
        "from django.core.serializers.json import DjangoJSONEncoder\n"
        f"from tender_selection.models import {model}\n"
        f"row = {model}.objects.filter(pk=1).values({', '.join(repr(field) for field in fields)}).first()\n"
        "print(json.dumps(row, cls=DjangoJSONEncoder, ensure_ascii=False))\n"
    )
    result = subprocess.run(
        ["docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
         container, "python", "manage.py", "shell", "--no-imports", "-c", source],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def save(directory, name, data):
    path = directory / name
    with path.open("x", encoding="utf-8") as output:
        os.fchmod(output.fileno(), 0o600)
        json.dump(data, output, ensure_ascii=False, indent=2, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())


def main():
    old = read_settings("psadmin-web-1", "FilterSettings", ())
    new = read_settings("psadmin-test-test-web-1", "EisIntakeSettings", (
        "scope", "rules", "enabled",
    ))
    if old is None or new is None or not new["scope"] or not new["rules"]:
        raise SystemExit("Expected saved filter settings in both databases.")
    root = Path.home() / "psadmin-release-private" / "filters"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    directory = Path(tempfile.mkdtemp(prefix=stamp, dir=root))
    save(directory, "prod-legacy.json", old)
    save(directory, "test-intake.json", new)
    print("Saved PROD legacy filters and TEST intake settings in private server directory:", directory)


if __name__ == "__main__":
    main()
