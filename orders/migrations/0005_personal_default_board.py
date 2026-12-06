from django.conf import settings
from django.db import migrations


def initialize_defaults(apps, schema_editor):
    User = apps.get_model(settings.AUTH_USER_MODEL)
    Board = apps.get_model("tenders", "WorkBoard")
    Column = apps.get_model("tenders", "WorkBoardColumn")
    Preferences = apps.get_model("orders", "OrderPreferences")
    db = schema_editor.connection.alias
    for user_id in User.objects.using(db).values_list("pk", flat=True).iterator():
        boards = Board.objects.using(db).filter(created_by_id=user_id)
        board = boards.filter(name="Заказы в исполнении", columns__kind="queue").order_by("pk").first()
        if board is None:
            board = boards.filter(name="Заказы", columns__kind="queue").exclude(cards__task__isnull=False).exclude(cards__tender__isnull=False).order_by("pk").first()
            if board is not None:
                board.name = "Заказы в исполнении"
                board.save(using=db, update_fields=["name"])
        if board is None:
            board = Board.objects.using(db).create(created_by_id=user_id, name="Заказы в исполнении")
            Column.objects.using(db).bulk_create([
                Column(board=board, name="В очереди", kind="queue", position=0),
                Column(board=board, name="Готово", kind="done", position=1),
            ])
        Preferences.objects.using(db).update_or_create(user_id=user_id, defaults={"default_board_id": board.pk})


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0004_orderpreferences"),
        ("tenders", "0068_remove_workboardcard_workboard_card_exactly_one_subject_and_more"),
    ]
    operations = [migrations.RunPython(initialize_defaults, migrations.RunPython.noop)]
