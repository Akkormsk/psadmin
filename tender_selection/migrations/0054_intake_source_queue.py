from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("tender_selection", "0053_eis_direct_intake")]
    operations = [
        migrations.AddField(model_name="eiscollectioncell", name="source", field=models.CharField(max_length=12, default="eis", db_default="eis", db_index=True)),
        migrations.AddField(model_name="eisrequestreceipt", name="source", field=models.CharField(max_length=12, default="eis", db_default="eis", db_index=True)),
        migrations.RemoveConstraint(model_name="eiscollectioncell", name="eis_unique_collection_cell"),
        migrations.AddConstraint(model_name="eiscollectioncell", constraint=models.UniqueConstraint(fields=["source","window_start","period","region","document_type"], name="intake_unique_collection_cell")),
    ]
