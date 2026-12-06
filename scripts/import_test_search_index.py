"""Import TEST search facts without TEST tender cards or manual decisions."""
import hashlib
import json
import os
import sys
from datetime import datetime

import django
from django.db import connection, transaction
from django.db.models import JSONField
from django.utils import timezone
from psycopg import sql
from psycopg.types.json import Jsonb

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

from tender_selection.models import EisIntakeSettings, TenderHistory


def main(path):
    config = EisIntakeSettings.objects.filter(pk=1).values("scope", "rules").first()
    if not config:
        raise SystemExit("PROD intake settings missing")
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()
    fields = [field for field in TenderHistory._meta.concrete_fields
              if field.name not in ("id", "tender")]
    columns = [field.column for field in fields]
    table = sql.Identifier(TenderHistory._meta.db_table)
    column_sql = sql.SQL(", ").join(sql.Identifier(column) for column in columns)
    read_count = 0
    with open(path, encoding="utf-8") as stream:
        header = json.loads(next(stream))
        if header.get("kind") != "search_index" or header.get("filter_fingerprint") != fingerprint:
            raise SystemExit("TEST and PROD intake filters do not match")
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("CREATE TEMP TABLE import_search_index AS SELECT {} FROM {} WHERE false")
                               .format(column_sql, table))
                raw_cursor = cursor.cursor
                with raw_cursor.copy(sql.SQL("COPY import_search_index ({}) FROM STDIN")
                                     .format(column_sql)) as copy:
                    for line in stream:
                        row = json.loads(line)
                        if row.get("source") not in ("eis", "eat") or not row.get("purchase_number") or not row.get("eis_index"):
                            raise ValueError("Invalid TEST search index record")
                        decision = row.get("decision_source") == "auto"
                        if not decision:
                            for key in ("rule_version", "filtered_out", "reason_code", "decision_at"):
                                row.pop(key, None)
                        row["own_funnel"] = False
                        row["purged_at"] = timezone.now()
                        item = TenderHistory(**row)
                        values = []
                        for field in fields:
                            value = getattr(item, field.attname)
                            if isinstance(field, JSONField):
                                value = Jsonb(value)
                            values.append(value)
                        copy.write_row(tuple(values))
                        read_count += 1
                cursor.execute(sql.SQL("""
                    INSERT INTO {} ({})
                    SELECT {} FROM import_search_index src
                    WHERE NOT EXISTS (
                        SELECT 1 FROM {} existing
                        WHERE existing.source = src.source
                          AND existing.purchase_number = src.purchase_number
                    )
                    ON CONFLICT DO NOTHING
                """).format(table, column_sql,
                            sql.SQL(", ").join(sql.SQL("src.") + sql.Identifier(c) for c in columns), table))
                inserted = cursor.rowcount
                cursor.execute(sql.SQL("""
                    UPDATE {} existing SET
                        eis_index = src.eis_index,
                        eis_observed_at = src.eis_observed_at
                    FROM import_search_index src
                    WHERE existing.source = src.source
                      AND existing.law = src.law
                      AND existing.purchase_number = src.purchase_number
                      AND existing.eis_index = '{{}}'::jsonb
                """).format(table))
                updated = cursor.rowcount
    print(json.dumps({"test_index_rows": read_count, "prod_new_index_rows": inserted,
                      "prod_existing_filled": updated}), flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
