from django.db import migrations, models

from tenders.tender_execution_snapshot_v1 import create_execution_task


def convert_existing_cards(apps, schema_editor):
    using = schema_editor.connection.alias
    Card = apps.get_model("tenders", "WorkBoardCard")
    for card in Card.objects.using(using).filter(tender__isnull=False, task__isnull=True).select_related("tender").iterator():
        task = create_execution_task(apps, using, card.tender)
        # Preserve the card ID, board, column, position, timestamps and origin.
        Card.objects.using(using).filter(pk=card.pk).update(task_id=task.pk)
    # PostgreSQL deferred foreign-key events must be checked before the next
    # ALTER TABLE; keep schema and conversion in the same atomic migration.
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def protect_execution_history(apps, schema_editor):
    Card = apps.get_model("tenders", "WorkBoardCard")
    if Card.objects.using(schema_editor.connection.alias).filter(tender__isnull=False, task__isnull=False).exists():
        raise RuntimeError("Rollback would discard the new execution linkage. Restore a verified pre-release backup instead.")


class Migration(migrations.Migration):
    dependencies = [("tenders", "0068_remove_workboardcard_workboard_card_exactly_one_subject_and_more")]
    operations = [
        migrations.RemoveConstraint(model_name="workboardcard", name="workboard_card_exactly_one_subject"),
        migrations.RunPython(convert_existing_cards, protect_execution_history),
        migrations.AddConstraint(
            model_name="workboardcard",
            constraint=models.CheckConstraint(
                condition=(models.Q(task__isnull=False, order__isnull=True)
                           | models.Q(task__isnull=True, tender__isnull=True, order__isnull=False)),
                name="workboard_card_exactly_one_subject",
            ),
        ),
    ]
