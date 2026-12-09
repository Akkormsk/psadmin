from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cash", "0004_alter_bankpayment_updated_at_and_more")]
    operations = [
        migrations.AddField(model_name="bankpayment", name="is_in_scope",
            field=models.BooleanField("Счёт включён в синхронизацию", default=True)),
        migrations.AddField(model_name="banksyncstate", name="synced_accounts",
            field=models.JSONField("Счета последней успешной синхронизации", default=dict, blank=True)),
    ]
