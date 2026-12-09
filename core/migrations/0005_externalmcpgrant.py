from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('core', '0004_profile_theme'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [migrations.CreateModel(
        name='ExternalMCPGrant',
        fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('owner', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
            ('name', models.CharField(max_length=120, verbose_name='Интеграция')),
            ('digest', models.CharField(max_length=64, unique=True, editable=False)),
            ('tools', models.JSONField(default=list)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
            ('expires_at', models.DateTimeField()),
            ('revoked_at', models.DateTimeField(blank=True, null=True)),
        ],
    )]
