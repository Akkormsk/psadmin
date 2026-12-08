from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payroll", "0004_alter_orderrecord_accounting_period_and_more"),
                    migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.AddField(model_name="orderrecord", name="is_active",
            field=models.BooleanField("Учитывать в прибыли", default=True)),
        migrations.AlterField(model_name="orderrecord", name="manager",
            field=models.ForeignKey(to=settings.AUTH_USER_MODEL, verbose_name="Менеджер",
                on_delete=models.PROTECT, related_name="managed_order_records")),
        migrations.AlterField(model_name="orderrecord", name="created_by",
            field=models.ForeignKey(to=settings.AUTH_USER_MODEL, verbose_name="Создал",
                on_delete=models.PROTECT, related_name="created_order_records")),
    ]
