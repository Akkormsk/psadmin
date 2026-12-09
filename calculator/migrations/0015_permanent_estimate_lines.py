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
        migrations.AlterField(model_name="estimateline", name="estimate", field=models.ForeignKey(to="calculator.estimate", on_delete=models.CASCADE, related_name="lines", verbose_name="Расчёт")),
        migrations.AlterField(model_name="estimateline", name="category", field=models.CharField("Раздел", max_length=20, choices=[["paper","Бумага"],["konica","Печать · Konica"],["xerox","Печать · Xerox"],["postpress","Постпечатная обработка"],["embossing","Тиснение"],["wide_paper","Плоттер Canon · Бумага"],["wide_print","Плоттер Canon · Печать"],["wide_postpress","Плоттер Canon · Постпечатка"]])),
        migrations.AlterField(model_name="estimateline", name="price_item", field=models.ForeignKey(to="calculator.priceitem", null=True, blank=True, on_delete=models.SET_NULL, verbose_name="Позиция каталога")),
        migrations.AlterField(model_name="estimateline", name="name_snapshot", field=models.CharField("Название позиции", max_length=200)),
        migrations.AlterField(model_name="estimateline", name="unit_name", field=models.CharField("Единица измерения", max_length=40, default="ед.")),
        migrations.AlterField(model_name="estimateline", name="unit_price_snapshot", field=models.DecimalField("Цена за единицу", max_digits=12, decimal_places=4)),
        migrations.AlterField(model_name="estimateline", name="quantity", field=models.DecimalField("Количество", max_digits=12, decimal_places=2)),
        migrations.AlterField(model_name="estimateline", name="is_custom", field=models.BooleanField("Ручная позиция", default=False)),
    ]
