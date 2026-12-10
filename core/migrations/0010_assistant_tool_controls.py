from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0009_assistant_control_center")]
    operations = [
        migrations.AddField(model_name="assistantprofile", name="read_enabled", field=models.BooleanField(default=True)),
        migrations.AddField(model_name="assistantprofile", name="write_enabled", field=models.BooleanField(default=True)),
    ]
