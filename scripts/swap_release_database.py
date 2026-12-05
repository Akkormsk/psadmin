"""Switch a verified frozen production copy or reverse the switch before reopening writes.

The admin connection must target a separate maintenance database. Backups,
stop/health checks and release approval are the caller's responsibility.
"""
import argparse
import json
import os

import psycopg
from psycopg import sql


class SwapError(RuntimeError):
    pass


def swap(conn, active, staged, previous, *, active_oid, staged_oid):
    if len({active, staged, previous, conn.info.dbname}) != 4:
        raise SwapError("The live, staged, retained and maintenance database names must differ.")
    with conn.transaction(), conn.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ["psadmin-release-database-swap"])
        cursor.execute("SHOW max_identifier_length")
        max_length = int(cursor.fetchone()[0])
        if any(len(name.encode()) > max_length for name in (active, staged, previous)):
            raise SwapError("A database name exceeds PostgreSQL's identifier length.")
        cursor.execute("SELECT datname, oid, datallowconn FROM pg_database WHERE datname = ANY(%s)",
                       ([active, staged, previous],))
        databases = {name: (oid, allowed) for name, oid, allowed in cursor.fetchall()}
        if databases.get(active) == (staged_oid, True) and staged not in databases and databases.get(previous) == (active_oid, False):
            return "already_switched"
        if (databases.get(active, (None,))[0] != active_oid
                or databases.get(staged, (None,))[0] != staged_oid or previous in databases):
            raise SwapError("Unexpected database layout. Nothing was renamed.")
        for name in (active, staged):
            cursor.execute(sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false").format(sql.Identifier(name)))
        cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = ANY(%s)",
                       ([active, staged],))
        if cursor.fetchone()[0]:
            raise SwapError("Database connections are still open. Close the service and workers first.")
        for source, destination in ((active, previous), (staged, active)):
            cursor.execute(sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                sql.Identifier(source), sql.Identifier(destination),
            ))
        cursor.execute(sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS true").format(sql.Identifier(active)))
    return "switched"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--active", required=True)
    parser.add_argument("--staged", required=True)
    parser.add_argument("--retain", required=True)
    parser.add_argument("--expected-active-oid", required=True, type=int)
    parser.add_argument("--expected-staged-oid", required=True, type=int)
    args = parser.parse_args()
    with psycopg.connect(host=os.environ["DB_HOST"], port=os.environ.get("DB_PORT", "5432"),
                         dbname=os.environ["DB_MAINTENANCE_NAME"], user=os.environ["DB_USER"],
                         password=os.environ.get("DB_PASSWORD", ""), autocommit=True) as conn:
        try:
            result = swap(conn, args.active, args.staged, args.retain,
                          active_oid=args.expected_active_oid, staged_oid=args.expected_staged_oid)
        except SwapError as exc:
            raise SystemExit(str(exc)) from exc
    print(json.dumps({"result": result, "active": args.active, "retained": args.retain}))


if __name__ == "__main__":
    main()
