from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenders", "0068_remove_workboardcard_workboard_card_exactly_one_subject_and_more")]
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
