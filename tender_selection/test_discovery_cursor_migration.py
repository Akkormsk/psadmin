from datetime import datetime, timezone

from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from .models import DiscoveryCursor


class DiscoveryCursorMigrationTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        key = ("tender_selection", "0044_discoverycursor")
        self.migration = executor.loader.get_migration(*key)
        self.state = executor.loader.project_state([key], at_end=False)
        # The standard test migration created the identical table. Simulate the
        # older release owning it while exercising 0044's real frozen operation.
        recorder = MigrationRecorder(connection)
        legacy = ("tender_selection", "0040_discoverycursor")
        recorder.record_applied(*legacy)
        self.addCleanup(recorder.record_unapplied, *legacy)
        self.existing = DiscoveryCursor.objects.create(
            query_key="saved-region-and-filter",
            through_at=datetime(2026, 12, 1, 9, 40, tzinfo=timezone.utc),
        )

    def test_reuses_legacy_cursor_table_and_keeps_it_on_reverse(self):
        with connection.schema_editor() as editor:
            self.migration.apply(self.state.clone(), editor)
        with connection.schema_editor() as editor:
            self.migration.unapply(self.state.clone(), editor)

        row = DiscoveryCursor.objects.get(query_key=self.existing.query_key)
        self.assertEqual((row.pk, row.through_at), (self.existing.pk, self.existing.through_at))
        new = DiscoveryCursor.objects.create(query_key="new-filter", through_at=row.through_at)
        self.assertGreater(new.pk, row.pk)

    def test_rejects_an_incompatible_existing_table(self):
        if connection.vendor != "postgresql":
            self.skipTest("Alter varchar length on PostgreSQL.")
        table = connection.ops.quote_name(DiscoveryCursor._meta.db_table)
        key = DiscoveryCursor._meta.get_field("query_key")
        column = connection.ops.quote_name(key.column)
        with self.assertRaisesRegex(RuntimeError, "differs"), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE varchar({key.max_length + 1})")
            with connection.schema_editor() as editor:
                self.migration.apply(self.state.clone(), editor)
        self.assertTrue(DiscoveryCursor.objects.filter(pk=self.existing.pk).exists())
