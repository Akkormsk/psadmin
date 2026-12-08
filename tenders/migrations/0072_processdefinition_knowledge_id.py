import uuid

from django.db import migrations, models


def fill_knowledge_ids(apps, schema_editor):
    stages = apps.get_model("tenders", "ProcessDefinition").objects.using(schema_editor.connection.alias)
    for pk in stages.filter(knowledge_id__isnull=True).values_list("pk", flat=True).iterator():
        stages.filter(pk=pk).update(knowledge_id=uuid.uuid4())


class Migration(migrations.Migration):
    dependencies = [("tenders", "0071_tenderline_is_active")]
    operations = [
        migrations.AddField(model_name="processdefinition", name="knowledge_id",
            field=models.UUIDField("ID переноса этапа", null=True, editable=False)),
        migrations.RunPython(fill_knowledge_ids, migrations.RunPython.noop),
        migrations.AlterField(model_name="processdefinition", name="knowledge_id",
            field=models.UUIDField("ID переноса этапа", default=uuid.uuid4, unique=True, editable=False)),
    ]
