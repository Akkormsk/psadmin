from django.db import migrations, models
from django.db.migrations.recorder import MigrationRecorder


LEGACY_MIGRATION = ("tender_selection", "0040_discoverycursor")


class CreateDiscoveryCursor(migrations.CreateModel):
    """Create the cursor table, or adopt the same table made by the PROD graph."""

    @staticmethod
    def _legacy_applied(connection):
        return LEGACY_MIGRATION in MigrationRecorder(connection).applied_migrations()

    @staticmethod
    def _verify_table(connection, model):
        introspection = connection.introspection
        table = model._meta.db_table
        with connection.cursor() as cursor:
            tables = {item.name: item.type for item in introspection.get_table_list(cursor)}
            if tables.get(table) != "t":
                raise RuntimeError(f"{LEGACY_MIGRATION[1]} is recorded but its table {table} is missing.")
            columns = {item.name: item for item in introspection.get_table_description(cursor, table)}
            constraints = introspection.get_constraints(cursor, table).values()
            sequences = introspection.get_sequences(cursor, table)
            key = model._meta.get_field("query_key")
            expected_types = {
                "id": "AutoField" if connection.vendor == "sqlite" else "BigAutoField",
                "query_key": key.get_internal_type(),
                "through_at": "DateTimeField",
            }
            actual_types = {
                name: introspection.get_field_type(column.type_code, column)
                for name, column in columns.items()
            }
            has_id_pk = any(item["primary_key"] and item["columns"] == ["id"] for item in constraints)
            has_unique_key = any(
                item["unique"] and not item["index"] and item["columns"] == [key.column]
                for item in constraints
            )
            compatible = (
                actual_types == expected_types
                and not any(column.null_ok for column in columns.values())
                and columns[key.column].display_size == key.max_length
                and has_id_pk and has_unique_key
                and any(sequence["column"] == "id" for sequence in sequences)
            )
            if compatible and connection.vendor == "postgresql":
                cursor.execute("SELECT 'varchar'::regtype::oid, 'timestamptz'::regtype::oid")
                key_type, timestamp_type = cursor.fetchone()
                compatible = (columns[key.column].type_code, columns["through_at"].type_code) == (
                    key_type, timestamp_type,
                )
        if not compatible:
            raise RuntimeError(f"Schema of {table} differs from the recorded {LEGACY_MIGRATION[1]}.")

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            if self._legacy_applied(schema_editor.connection):
                self._verify_table(schema_editor.connection, model)
                return
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        # The legacy migration still owns its table and data.
        if not self._legacy_applied(schema_editor.connection):
            super().database_backwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    dependencies = [("tender_selection", "0043_filtersettings_sources_alter_filtersettings_laws")]
    operations = [CreateDiscoveryCursor(
        name="DiscoveryCursor",
        fields=[("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("query_key", models.CharField("Отпечаток первичного фильтра", max_length=64, unique=True)),
                ("through_at", models.DateTimeField("Подтверждённая граница обновления источника"))],
        options={"verbose_name": "Курсор первичного сбора", "verbose_name_plural": "Курсоры первичного сбора"},
    )]
