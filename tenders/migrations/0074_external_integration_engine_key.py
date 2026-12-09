from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenders", "0073_chat_engine_control")]
    operations = [
        migrations.AlterField(model_name="chatenginecontrol", name="mode",
                              field=models.CharField(max_length=100, blank=True, default="")),
    ]
