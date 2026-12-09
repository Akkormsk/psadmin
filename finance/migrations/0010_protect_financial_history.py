from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("finance", "0009_preserve_period_expenses"),
                    migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.AlterField(model_name="periodexpense", name="period",
            field=models.ForeignKey(to="finance.financialperiod", verbose_name="Учётный период",
                on_delete=models.PROTECT, related_name="expenses")),
        migrations.AlterField(model_name="payrollline", name="period",
            field=models.ForeignKey(to="finance.financialperiod", verbose_name="Учётный период",
                on_delete=models.PROTECT, related_name="payroll_lines")),
        migrations.AlterField(model_name="payrollline", name="manager",
            field=models.ForeignKey(to=settings.AUTH_USER_MODEL, verbose_name="Менеджер",
                null=True, blank=True, on_delete=models.PROTECT)),
    ]
