"""Private VDS operation: preserve a backup, sync index, clear old incoming."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


TEST = "psadmin-test-test-web-1"
PROD = "psadmin-web-1"
COLLECTOR = "psadmin-source-collector-1"
DB = "psadmin-db-1"
ROOT = Path(__file__).resolve().parent


def run(*args, input_file=None, output_file=None):
    with (open(input_file, "rb") if input_file else open(os.devnull, "rb")) as source:
        result = subprocess.run(args, stdin=source, stdout=output_file or subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1] if len(args)>1 else ''} failed: {result.stderr.decode(errors='replace')[-500:]}")
    return result.stdout.decode().strip() if output_file is None else None


def running(name):
    details = json.loads(run("docker", "inspect", name))[0]
    return details["State"]["Running"]


def main():
    private = Path.home() / "psadmin-release-private"
    private.mkdir(mode=0o700, exist_ok=True)
    os.chmod(private, 0o700)
    work = Path(tempfile.mkdtemp(prefix="incoming-cleanup-", dir=private))
    os.chmod(work, 0o700)
    index = work / "test-index.jsonl"
    backup = work / "prod-before-incoming-cleanup.dump"
    exporter = ROOT / "export_test_search_index.py"
    importer = ROOT / "import_test_search_index.py"
    cleaner = ROOT / "remove_old_incoming.py"
    if not all(p.is_file() for p in (exporter, importer, cleaner)):
        raise RuntimeError("Required scripts missing")
    with index.open("xb") as target:
        os.fchmod(target.fileno(), 0o600)
        run("docker", "exec", "-i", "-e", "PGOPTIONS=-c default_transaction_read_only=on",
            TEST, "python", "-", input_file=exporter, output_file=target)
    with index.open(encoding="utf-8") as source:
        if json.loads(source.readline()).get("kind") != "search_index":
            raise RuntimeError("Invalid TEST index export")
    with open("/tmp/autopull.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        was_running = running(COLLECTOR)
        if was_running:
            run("docker", "stop", COLLECTOR)
        try:
            with backup.open("xb") as target:
                os.fchmod(target.fileno(), 0o600)
                run("docker", "exec", DB, "pg_dump", "-U", "psadmin", "-d", "psadmin",
                    "-Fc", "--no-owner", "--no-acl", output_file=target)
            run("docker", "exec", "-i", DB, "pg_restore", "--list", input_file=backup)
            print("Fresh PROD database backup verified in private server storage.", flush=True)
            run("docker", "cp", str(index), f"{PROD}:/tmp/test-index.jsonl")
            run("docker", "cp", str(importer), f"{PROD}:/tmp/import_test_search_index.py")
            try:
                print(run("docker", "exec", PROD, "python", "/tmp/import_test_search_index.py",
                          "/tmp/test-index.jsonl"), flush=True)
                cleanup = run("docker", "exec", "-i", PROD, "python", "manage.py", "shell",
                              "--no-imports", input_file=cleaner)
                print(cleanup.splitlines()[-1], flush=True)
            finally:
                run("docker", "exec", PROD, "rm", "-f", "/tmp/test-index.jsonl",
                    "/tmp/import_test_search_index.py")
        finally:
            if was_running:
                run("docker", "start", COLLECTOR)
            print("PROD source collector running:", running(COLLECTOR), flush=True)
    print("Private backup directory:", work, flush=True)


if __name__ == "__main__":
    main()
