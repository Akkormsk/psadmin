from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tender_selection", "0054_intake_source_queue")]
    operations = [
        migrations.AlterField(model_name="tenderhistory", name="eis_index",
            field=models.JSONField("Индекс поиска ЕИС", default=dict, blank=True)),
        migrations.AlterField(model_name="tenderhistory", name="eis_observed_at",
            field=models.DateTimeField("Последнее наблюдение в ЕИС", null=True, blank=True, db_index=True)),
    ]
