from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenders", "0072_processdefinition_knowledge_id")]
    operations = [
        migrations.CreateModel(
            name="ChatEngineControl",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mode", models.CharField(blank=True, default="", max_length=8)),
                ("busy_token", models.CharField(blank=True, default="", max_length=32)),
            ],
        ),
    ]
