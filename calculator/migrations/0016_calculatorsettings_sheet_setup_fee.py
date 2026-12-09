from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("calculator", "0014_alter_estimategroup_calculator_type_and_more")]

    operations = [
        migrations.AddField(
            model_name="calculatorsettings",
            name="sheet_setup_fee",
            field=models.DecimalField(
                "Запуск заказа — листовая печать, ₽",
                max_digits=12, decimal_places=2, default=Decimal("500.00"),
                validators=[MinValueValidator(Decimal("0.00"))],
                help_text="Один раз на расчёт с расходом листовой бумаги, до скидок и НДС. Не применяется к Canon.",
            ),
        ),
    ]
