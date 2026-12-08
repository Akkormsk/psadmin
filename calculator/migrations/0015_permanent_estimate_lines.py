from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("calculator", "0014_alter_estimategroup_calculator_type_and_more")]
    operations = [
        migrations.AddField(model_name="estimate", name="request_key",
            field=models.UUIDField("Ключ создания", unique=True, null=True, blank=True, editable=False)),
        migrations.AddField(model_name="estimateline", name="creation_key",
            field=models.UUIDField("Ключ создания строки", null=True, blank=True, editable=False)),
        migrations.AddField(model_name="estimateline", name="is_active",
            field=models.BooleanField("Включена в расчёт", default=True)),
        migrations.AddConstraint(model_name="estimateline", constraint=models.UniqueConstraint(
            fields=["estimate", "creation_key"], name="calculator_unique_line_creation")),
    ]
