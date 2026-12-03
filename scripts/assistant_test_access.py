"""Run inside the TEST Django container; no external API or model calls."""
import json
import os
import base64
import gzip
from uuid import UUID, uuid5
from django.db import connection, transaction
from django.contrib.auth import get_user_model
from tenders.models import OwnerInteraction, Task, WorkBoard, WorkBoardCard
from tenders.assistant_board_access import access, administrator, board_snapshot


def verify_connection(user, request):
    """One atomic smoke scenario; the original board must survive unchanged."""
    operation_id = str(UUID(request["operation_id"]))
    get_user_model().objects.select_for_update().get(pk=user.pk)
    receipt = OwnerInteraction.objects.filter(
        context__kind="assistant_board_access_verification",
        context__owner_id=user.pk, context__operation_id=operation_id,
    ).first()
    if receipt:
        return {**receipt.context["result"], "replayed": True}
    board = WorkBoard.objects.select_for_update(no_key=True).get(pk=request["board_id"])
    list(board.cards.select_for_update().order_by("pk"))
    before = board_snapshot(board)

    def action(stage, identifier, arguments):
        preview = access(user, {
            "mode": "preview", "request_id": str(uuid5(UUID(operation_id), stage)),
            "action": identifier, "arguments": arguments,
        }, run_url=os.environ["ASSISTANT_RUN_URL"])
        confirmation = {"mode": "apply", "request_id": preview["request_id"], "digest": preview["digest"]}
        result = access(user, confirmation, run_url=os.environ["ASSISTANT_RUN_URL"])
        repeated = access(user, confirmation, run_url=os.environ["ASSISTANT_RUN_URL"])
        assert repeated["replayed"] and repeated["result"] == result["result"]
        return result["result"]

    created = action("create", "workboard.task_create", {
        "board_id": board.pk, "name": f"Проверка доступа Codex {operation_id}",
    })
    action("edit", "workboard.task_edit", {
        "card_id": created["card_id"], "action": "edit_task",
        "name": f"Проверка доступа Codex {operation_id}", "description": "Временная проверка записи",
    })
    assert Task.objects.get(pk=created["task_id"]).description == "Временная проверка записи"
    done = board.columns.get(kind="done")
    action("move", "workboard.card_move", {"card_id": created["card_id"], "column_id": done.pk})
    assert WorkBoardCard.objects.get(pk=created["card_id"]).column_id == done.pk
    action("delete", "workboard.card_delete", {"card_id": created["card_id"]})
    assert not WorkBoardCard.objects.filter(pk=created["card_id"]).exists()
    assert not Task.objects.filter(pk=created["task_id"]).exists()
    assert board_snapshot(board) == before, "Original board changed during verification"
    result = {"actor": user.get_username(), "board_id": board.pk, "board": board.name,
              "cards_before": len(before["cards"]), "cards_after": board.cards.count(),
              "create": True, "edit": True, "move": True, "delete": True,
              "retries_without_duplicates": True, "original_cards_unchanged": True,
              "temporary_card_removed": True, "replayed": False}
    OwnerInteraction.objects.create(status="answered", question="Проверка доступа к доскам TEST", context={
        "kind": "assistant_board_access_verification", "owner_id": user.pk,
        "operation_id": operation_id, "result": result, "run_url": os.environ["ASSISTANT_RUN_URL"],
    })
    return result

request = json.loads(os.environ["ASSISTANT_TEST_REQUEST"])
if "commands_gzip_base64" in request:
    if "commands" in request:
        raise ValueError("Specify one form of the change list")
    request["commands"] = json.loads(gzip.decompress(base64.b64decode(request.pop("commands_gzip_base64"), validate=True)))
with transaction.atomic():
    if request["mode"] in {"identity", "catalog", "read", "boards"}:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
    if request["mode"] == "identity":
        result = {"administrators": [
            {"username": user.get_username(), "boards": list(WorkBoard.objects.filter(created_by=user).values("id", "name"))}
            for user in get_user_model().objects.filter(is_active=True, is_superuser=True)
        ]}
    elif request["mode"] == "verify":
        result = verify_connection(administrator(request.get("username")), request)
    else:
        result = access(administrator(request.get("username")), request,
                        run_url=os.environ["ASSISTANT_RUN_URL"])
print(json.dumps(result, ensure_ascii=False, default=str))
