from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("core", "0007_timeweb_agent_connection_mcp_call")]
    operations = [
        migrations.RenameModel(old_name="TimewebAgentConnection", new_name="ExternalAgentConnection"),
        migrations.AlterField(model_name="externalagentconnection", name="owner",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
        migrations.AlterField(model_name="externalagentconnection", name="base_url",
            field=models.URLField("URL агента", max_length=2048)),
        migrations.AddField(model_name="externalagentconnection", name="grant",
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                       related_name="agent_connection", to="core.externalmcpgrant")),
        migrations.AddField(model_name="externalagentconnection", name="api_kind",
            field=models.CharField(default="chat_completions", max_length=32)),
        migrations.AddField(model_name="externalagentconnection", name="api_model",
            field=models.CharField("Модель API", blank=True, default="", max_length=200)),
    ]
