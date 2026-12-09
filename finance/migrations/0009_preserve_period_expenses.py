from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("finance", "0008_alter_managerkpirate_manager_and_more")]
    operations = [
        migrations.AddField(model_name="periodexpense", name="is_active",
            field=models.BooleanField("Учитывать в периоде", default=True)),
        migrations.AlterField(model_name="periodexpense", name="template",
            field=models.ForeignKey(to="finance.operatingexpense", verbose_name="Постоянный расход",
                null=True, blank=True, on_delete=models.PROTECT)),
    ]
