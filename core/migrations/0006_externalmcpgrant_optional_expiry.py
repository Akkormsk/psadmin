from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('core', '0005_externalmcpgrant')]
    operations = [
        migrations.AlterField(
            model_name='externalmcpgrant',
            name='expires_at',
            field=models.DateTimeField(null=True, blank=True),
        ),
    ]
