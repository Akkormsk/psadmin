from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("core", "0008_unify_external_agent_connection")]
    operations = [
        migrations.CreateModel(
            name="AssistantProfile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("instructions", models.TextField(blank=True, default="")),
                ("proactivity", models.CharField(choices=[("off", "Выключена"), ("important", "Важные новые знания"), ("corrections", "Только явные исправления")], default="off", max_length=20)),
                ("management_token", models.BinaryField(default=bytes, editable=False)),
                ("management_agent_id", models.CharField(blank=True, default="", max_length=80)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("grant", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="assistant_profile", to="core.externalmcpgrant")),
            ],
        ),
        migrations.CreateModel(
            name="AssistantSkill",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("when_to_use", models.TextField()),
                ("instruction", models.TextField()),
                ("revision", models.PositiveIntegerField(default=1)),
                ("history", models.JSONField(default=list)),
                ("remote_id", models.CharField(blank=True, default="", max_length=80)),
                ("remote_version", models.PositiveIntegerField(blank=True, null=True)),
                ("published_revision", models.PositiveIntegerField(default=0)),
                ("remote_enabled", models.BooleanField(default=False)),
                ("sync_uncertain", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("profile", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="skills", to="core.assistantprofile")),
            ],
        ),
    ]
