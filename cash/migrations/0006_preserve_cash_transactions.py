from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cash", "0005_bank_sync_scope")]
    operations = [
        migrations.AddField(model_name="cashtransaction", name="is_active",
            field=models.BooleanField("Учитывать в остатке", default=True)),
    ]
