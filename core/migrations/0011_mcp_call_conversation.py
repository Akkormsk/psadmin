from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0010_assistant_tool_controls")]
    operations = [
        migrations.AddField(model_name="externalmcpcall", name="conversation_id",
                            field=models.PositiveBigIntegerField(null=True, blank=True, db_index=True)),
    ]
