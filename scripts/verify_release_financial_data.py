"""Read-only before/after check for a rehearsal or release database.

Use the normal PostgreSQL DB_* connection variables. Keep the baseline inside
the isolated environment. It contains columns, IDs and hashes, not row values.
"""
import argparse
import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg import sql
from django.core.serializers.json import DjangoJSONEncoder

FINANCIAL_APPS = ("calculator_", "cash_", "finance_", "payroll_")
SAVED_CALCULATIONS = {
    "tenders_order", "tenders_orderestimate", "tenders_orderline",
    "tenders_tenderestimate", "tenders_tenderline", "tender_selection_discoverycursor",
    "tender_selection_tender", "tender_selection_documentpreview",
    "tender_selection_contractstat", "tender_selection_tenderdismissalfeedback",
    "core_profile", "core_profilebackground",
    "core_externalmcpgrant", "core_externalagentconnection",
    "core_assistantprofile", "core_assistantskill", "core_assistantmemory", "tenders_tenderknowledgesource",
    "tenders_conversationattachment", "tenders_providerknowledgestaging",
}


def json_value(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"sha256": hashlib.sha256(value).hexdigest(), "bytes": len(value)}
    if isinstance(value, Decimal):
        # A different decimal scale doesn't change the saved monetary value.
        fixed = format(value, "f")
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed
    return str(value)


def digest(row):
    document = json.dumps(row, default=json_value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(document.encode()).hexdigest()


def compare(expected, current):
    problems = []
    for table, baseline in expected.items():
        actual = current.get(table)
        if actual is None:
            problems.append(f"{table}: missing table or historical columns")
            continue
        original_rows = baseline["rows"]
        actual_rows = actual["rows"]
        missing = original_rows.keys() - actual_rows.keys()
        changed = {pk for pk in original_rows.keys() & actual_rows.keys() if original_rows[pk] != actual_rows[pk]}
        additional = actual_rows.keys() - original_rows.keys()
        if missing or changed or additional:
            problems.append(f"{table}: missing={len(missing)}, changed={len(changed)}, added={len(additional)}")
    return problems


def schema_columns(cursor):
    cursor.execute("""
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
        ORDER BY table_name, ordinal_position
    """)
    tables = {}
    for table, field in cursor.fetchall():
        if table.startswith(FINANCIAL_APPS) or table in SAVED_CALCULATIONS:
            tables.setdefault(table, []).append(field)
    return tables


LEGACY_TRACE_FIELDS = (
    "id", "law", "purchase_number", "title", "okpd2", "max_price",
    "plus_hits", "filtered_out", "was_opened", "purged_at",
)


def trace_evidence(cursor, *, migrated):
    if migrated:
        cursor.execute("""
            SELECT evidence
            FROM tender_selection_incomingtrace
            CROSS JOIN LATERAL jsonb_array_elements(legacy_data->'incoming_traces') AS evidence
        """)
        evidence = (entry for (entry,) in cursor)
    else:
        cursor.execute(sql.SQL("SELECT {} FROM tender_selection_incomingtrace").format(
            sql.SQL(", ").join(map(sql.Identifier, LEGACY_TRACE_FIELDS)),
        ))
        evidence = (
            json.loads(json.dumps(dict(zip(LEGACY_TRACE_FIELDS, row)), cls=DjangoJSONEncoder))
            for row in cursor
        )
    rows = {}
    for entry in evidence:
        key = str(entry["id"])
        if key in rows:
            raise ValueError("Duplicate original incoming trace in history.")
        rows[key] = digest(entry)
    return {"columns": list(LEGACY_TRACE_FIELDS), "rows": rows}


def snapshot(connection, expected=None):
    with connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SET LOCAL TIME ZONE 'UTC'")
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
        tables = schema_columns(cursor)
        projections = (
            {table: values["columns"] for table, values in expected.items()} if expected is not None else tables
        )
        checks = {}
        for table, fields in projections.items():
            if table == "legacy_incoming_traces":
                continue
            if "id" not in fields:
                raise ValueError(f"{table}: explicit comparison for the primary key is required")
            if not set(fields) <= set(tables.get(table, [])):
                continue
            statement = sql.SQL("SELECT {} FROM {}.{} ORDER BY id").format(
                sql.SQL(", ").join(map(sql.Identifier, fields)),
                sql.Identifier(schema),
                sql.Identifier(table),
            )
            id_index = fields.index("id")
            # Some saved previews contain large text. Read them in a server-side
            # cursor rather than buffering the full table in the client process.
            with connection.cursor(name="release_proof_rows") as rows:
                rows.itersize = 1  # A large document must not be buffered beside other rows.
                rows.execute(statement)
                hashes = {str(row[id_index]): digest(row) for row in rows}
            checks[table] = {"columns": fields, "rows": hashes}
        if expected is None or "legacy_incoming_traces" in expected:
            cursor.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                    AND table_name = 'tender_selection_incomingtrace' AND column_name = 'legacy_data'
                )
            """)
            checks["legacy_incoming_traces"] = trace_evidence(cursor, migrated=cursor.fetchone()[0])
        return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("snapshot", "compare"))
    parser.add_argument("baseline", type=Path)
    args = parser.parse_args()
    expected = json.loads(args.baseline.read_text()) if args.mode == "compare" else None
    with psycopg.connect(
        host=os.environ["DB_HOST"], port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"], password=os.environ.get("DB_PASSWORD", ""),
        options="-c default_transaction_read_only=on",
    ) as connection:
        current = snapshot(connection, expected)
    if not current:
        raise SystemExit("No selected data tables found.")
    if expected is None:
        with os.fdopen(
            os.open(args.baseline, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
        ) as output:
            json.dump(current, output, ensure_ascii=False)
        print(f"Recorded {len(current)} tables.")
        return
    problems = compare(expected, current)
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"Matched {len(current)} tables and {sum(len(t['rows']) for t in current.values())} historical rows.")


if __name__ == "__main__":
    main()
