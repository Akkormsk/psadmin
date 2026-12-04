from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("tender_selection", "0052_tender_result_snapshots")]
    operations = [
        migrations.AddField(model_name="tenderhistory", name="eis_index", field=models.JSONField(default=dict, blank=True)),
        migrations.AddField(model_name="tenderhistory", name="eis_observed_at", field=models.DateTimeField(null=True, blank=True, db_index=True)),
        migrations.CreateModel(name="EisIntakeSettings", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("scope", models.JSONField(default=dict, blank=True)),
            ("rules", models.JSONField(default=dict, blank=True)),
            ("enabled", models.BooleanField(default=False)),
            ("started_at", models.DateTimeField(null=True, blank=True)),
            ("controller", models.JSONField(default=dict, blank=True)),
        ]),
        migrations.CreateModel(name="EisWordPreset", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("name", models.CharField(max_length=150, unique=True)),
            ("words", models.JSONField(default=dict)),
            ("updated_at", models.DateTimeField(auto_now=True)),
        ]),
        migrations.CreateModel(name="EisCollectionCell", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("window_start", models.DateTimeField(db_index=True)),
            ("period", models.CharField(max_length=4, default="hour")),
            ("region", models.CharField(max_length=2)),
            ("document_type", models.CharField(max_length=40)),
            ("state", models.CharField(max_length=16, default="pending", db_index=True)),
            ("attempts", models.PositiveIntegerField(default=0)),
            ("retry_at", models.DateTimeField(null=True, blank=True)),
            ("finished_at", models.DateTimeField(null=True, blank=True)),
            ("stats", models.JSONField(default=dict)),
            ("error", models.CharField(max_length=160, blank=True)),
        ], options={"constraints":[models.UniqueConstraint(fields=["window_start","period","region","document_type"],name="eis_unique_collection_cell")]}),
        migrations.CreateModel(name="EisRequestReceipt", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("at", models.DateTimeField(db_index=True)),
            ("kind", models.CharField(max_length=24)),
        ]),
    ]
