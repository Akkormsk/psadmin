"""Remove only unused temporary databases created by failed PROD release attempts."""
import json
import re
import subprocess


def query(statement):
    return subprocess.check_output(
        ["docker", "exec", "psadmin-db-1", "psql", "-XAt", "-U", "psadmin",
         "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", statement], text=True,
    ).strip()


def main():
    revision = subprocess.check_output(
        ["docker", "exec", "psadmin-web-1", "cat", "/app/.release-sha"], text=True,
    ).strip()
    if revision != "d7eef6bea03d402fd9f149e837c9abedd3a52170":
        raise SystemExit("PROD revision changed; temporary copies require a new review.")
    rows = query("SELECT datname, pg_database_size(oid), "
                 "(SELECT count(*) FROM pg_stat_activity WHERE datname = d.datname) "
                 "FROM pg_database d WHERE datname LIKE 'psadmin_next_%' ORDER BY datname")
    copies = []
    for row in rows.splitlines():
        name, size, connections = row.split("|")
        if not re.fullmatch(r"psadmin_next_[a-z0-9]{8}", name) or int(connections):
            raise SystemExit("A candidate database is unexpected or in use. Nothing removed.")
        copies.append((name, int(size)))
    print("Failed release copies:", json.dumps(copies))
    for name, _ in copies:
        query(f"DROP DATABASE {name}")
    print("Removed unused failed release copies:", len(copies))


if __name__ == "__main__":
    main()
