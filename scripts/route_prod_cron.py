"""Point existing PROD secondary jobs at the released code and environment."""
import datetime
import os
from pathlib import Path
import subprocess


SHA = "2525ffa9a4e29d72c927d131ffd9f69cb32f46ce"
STAGE = Path.home() / "psadmin-prod-release" / SHA / "deploy/vds"


def main():
    revision = subprocess.check_output(
        ["docker", "exec", "psadmin-web-1", "cat", "/app/.release-sha"], text=True,
    ).strip()
    if revision != SHA:
        raise SystemExit("PROD is not running the expected release.")
    probe = '''
from tender_selection.eis_intake_rules import direct_mode
from tender_selection.scheduler import background_collection_enabled
assert direct_mode() and background_collection_enabled()
print("Released secondary jobs are active without the legacy primary pull.")
'''
    result = subprocess.check_output(
        ["docker", "compose", "-f", str(STAGE / "compose.yml"), "run", "--rm", "-T",
         "--no-deps", "web", "python", "manage.py", "shell", "--no-imports", "-c", probe],
        text=True,
    )
    print(result.strip().splitlines()[-1])
    current = subprocess.check_output(["crontab", "-l"], text=True)
    old_path = "$HOME/psadmin/deploy/vds/run.sh"
    new_path = str(STAGE / "run.sh")
    lines = current.splitlines()
    changed = {"autopull_tick": 0, "collect_price_stats": 0}
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        for command in changed:
            if command in line:
                if old_path not in line and new_path not in line:
                    raise SystemExit("A production job has an unexpected command path.")
                lines[index] = line.replace(old_path, new_path)
                changed[command] += 1
    if changed != {"autopull_tick": 1, "collect_price_stats": 1}:
        raise SystemExit("Expected exactly one secondary and one statistics job.")
    if current == "\n".join(lines) + "\n":
        print("PROD secondary jobs already use the released code.")
        return
    directory = Path.home() / "psadmin-release-private"
    directory.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = directory / f"cron-before-release-{stamp}"
    with backup.open("x") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(current)
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n",
                   text=True, check=True)
    print("PROD secondary jobs now use the released code. Previous schedule saved privately.")


if __name__ == "__main__":
    main()
