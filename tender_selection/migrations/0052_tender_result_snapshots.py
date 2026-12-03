from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('tender_selection', '0051_active_tender_data_writes')]
    operations = [
        migrations.AddField(model_name='tenderhistory', name='participation_snapshot',
                            field=models.JSONField("Экономика перед торгами", default=dict, blank=True)),
        migrations.AddField(model_name='tenderhistory', name='completion_snapshot',
                            field=models.JSONField("Экономика при завершении", default=dict, blank=True)),
        migrations.AddField(model_name='tenderhistory', name='result_comment',
                            field=models.TextField("Комментарий к результату", blank=True)),
    ]
