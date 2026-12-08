from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenders", "0070_active_route_step_positions")]
    operations = [
        migrations.AddField(model_name="tenderline", name="is_active",
            field=models.BooleanField("Включена в расчёт", default=True)),
    ]
