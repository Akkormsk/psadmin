from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenders", "0069_tender_execution_tasks")]
    operations = [
        migrations.RemoveConstraint(
            model_name="componentoperationstep",
            name="unique_v2_route_step_position",
        ),
        migrations.AddConstraint(
            model_name="componentoperationstep",
            constraint=models.UniqueConstraint(
                fields=["route_plan", "position"],
                condition=~models.Q(status="superseded"),
                name="unique_v2_route_step_position",
            ),
        ),
    ]
