from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0005_personal_default_board")]
    operations = [
        migrations.AddField(model_name="orderline", name="is_active",
            field=models.BooleanField("Включена в расчёт", default=True)),
    ]
