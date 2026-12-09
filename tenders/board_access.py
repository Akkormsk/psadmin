"""Owner-authorized TEST access through the existing assistant library."""
import hashlib
import json
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction

from .business_read import execute, input_schema
from .business_registry import (
    AssistantToolError, available_resources, available_tools,
    confirmation_arguments, execute_tool, validate_tool_call,
)
from .models import OwnerFeedbackEvent, OwnerInteraction, WorkBoard, WorkBoardCard
from .workboards import task_progress

AUDIT_KIND = "assistant_board_access"
ACTION_SOURCE = "tenders.workboards."


def _json(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _digest(value):
    return hashlib.sha256(json.dumps(_json(value), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _row(obj):
    return {field.attname: getattr(obj, field.attname) for field in obj._meta.concrete_fields}


def board_snapshot(board):
    """Include task route criteria so a changed board invalidates its preview."""
    cards = []
    for card in board.cards.select_related("task", "column").order_by("pk"):
        data = {"card": _row(card)}
        if card.task_id:
            data["task"] = _row(card.task)
            data["items"] = []
            for item in task_progress(card.task)["items"]:
                data["items"].append({
                    "item": _row(item["item"]),
                    "plans": [_row(plan) for plan in item["item"].route_plans.order_by("pk")],
                    "steps": [{"step": _row(step["step"]), "checks": [_row(check) for check in step["checks"]]}
                              for step in item["steps"]],
                })
            archived_items = []
            for item in card.task.commercial_items.exclude(status="active").order_by("position", "pk"):
                archived_items.append({
                    "item": _row(item),
                    "plans": [_row(plan) for plan in item.route_plans.order_by("pk")],
                    "steps": [{"step": _row(step), "checks": [_row(check) for check in step.checkpoints.all()]}
                              for plan in item.route_plans.order_by("pk") for step in plan.steps.all()],
                })
            if archived_items:
                data["archived_items"] = archived_items
        cards.append(data)
    return {"board": _row(board), "columns": [_row(column) for column in board.columns.order_by("pk")], "cards": cards}


def _state(arguments):
    if "board_id" in arguments:
        board = WorkBoard.objects.select_for_update(no_key=True).get(pk=arguments["board_id"])
    elif "card_id" in arguments:
        board_id = WorkBoardCard.objects.values_list("board_id", flat=True).get(pk=arguments["card_id"])
        board = WorkBoard.objects.select_for_update(no_key=True).get(pk=board_id)
    else:
        return None
    # Shared task edits and moves lock their card too. Hold these locks until
    # execution and the receipt commit, preventing changes after the snapshot.
    list(board.cards.select_for_update().order_by("pk").values_list("pk", flat=True))
    return _digest(board_snapshot(board))


def _commands(context):
    return context["commands"] if "commands" in context else [context["command"]]


def _states(commands):
    card_ids = {command["arguments"]["card_id"] for command in commands if "card_id" in command["arguments"]}
    board_ids = {command["arguments"]["board_id"] for command in commands if "board_id" in command["arguments"]}
    board_ids.update(WorkBoardCard.objects.filter(pk__in=card_ids).values_list("board_id", flat=True))
    return {str(pk): _state({"board_id": pk}) for pk in sorted(board_ids)}


def administrator(username=None):
    users = get_user_model().objects.filter(is_active=True, is_superuser=True)
    if username:
        users = users.filter(**{get_user_model().USERNAME_FIELD: username})
    if users.count() != 1:
        raise AssistantToolError("Укажите однозначный логин активного администратора TEST")
    return users.get()


def access(user, request, *, run_url=""):
    if not user.is_active or not user.is_superuser:
        raise AssistantToolError("Доступ разрешён только активному администратору TEST")
    mode = request["mode"]
    tools = {tool["id"]: tool for tool in available_tools(user)
             if tool["available"] and tool["source"].startswith(ACTION_SOURCE)}
    if mode == "catalog":
        return {"actor": user.get_username(), "resources": available_resources(user), "actions": list(tools.values())}
    if mode == "read":
        resource = next((item for item in available_resources(user) if item["id"] == request["resource"]), None)
        if resource is None:
            raise AssistantToolError("Ресурс не опубликован в библиотеке")
        plan = dict(request.get("plan", {}))
        plan["entity"] = resource["entity"]
        return execute(user, plan) if request.get("plan") else input_schema(resource["entity"])
    if mode == "boards":
        boards = WorkBoard.objects.order_by("pk")
        if request.get("board_id") is not None:
            boards = boards.filter(pk=request["board_id"])
        return {"actor": user.get_username(), "boards": [_json(board_snapshot(board)) for board in boards]}
    if mode not in {"preview", "apply", "batch_preview", "batch_apply"}:
        raise AssistantToolError("Неизвестный режим доступа")

    request_id = str(UUID(request["request_id"]))
    with transaction.atomic():
        # Serialize receipts and retries across different GitHub Actions runs.
        actor = get_user_model().objects.select_for_update().get(pk=user.pk)
        if not actor.is_active or not actor.is_superuser:
            raise AssistantToolError("Права администратора отозваны")
        receipt = OwnerInteraction.objects.filter(
            context__kind=AUDIT_KIND, context__owner_id=user.pk, context__request_id=request_id,
        ).first()
        if mode in {"preview", "batch_preview"}:
            commands = request.get("commands") if mode == "batch_preview" else [
                {"action": request["action"], "arguments": request["arguments"]}]
            if not isinstance(commands, list) or not commands:
                raise AssistantToolError("Нужен непустой список изменений")
            changes = []
            for command in commands:
                tool = tools.get(command["action"])
                if tool is None:
                    raise AssistantToolError("Действие не относится к опубликованным операциям досок")
                validate_tool_call(tool["id"], actor, command["arguments"])
                changes.append({"action": tool["id"], "name": tool["name"],
                                "arguments": confirmation_arguments(tool, command["arguments"])})
            if receipt:
                if _commands(receipt.context) != commands:
                    raise AssistantToolError("Ключ запроса уже использован для другого изменения")
                return receipt.context["preview"]
            states = _states(commands)
            if "expected_states" in request and request["expected_states"] != states:
                raise AssistantToolError("Доска изменилась после подготовки списка изменений")
            preview = {"request_id": request_id, "executed": False}
            if mode == "preview":
                preview.update(changes[0])
            else:
                preview["changes"] = changes
            context = {"kind": AUDIT_KIND, "owner_id": user.pk, "request_id": request_id,
                       "commands": commands, "states": states, "run_url": run_url}
            preview["digest"] = _digest(context)
            context["preview"] = preview
            receipt = OwnerInteraction.objects.create(question="; ".join(sorted({change["name"] for change in changes})), context=_json(context))
            OwnerFeedbackEvent.objects.create(interaction=receipt, actor=actor, scope=AUDIT_KIND,
                                              payload={"kind": "preview", "run_url": run_url, "data": preview})
            return preview

        if not receipt or request.get("digest") != receipt.context["preview"]["digest"]:
            raise AssistantToolError("Нет соответствующего подтверждённого просмотра изменения")
        if receipt.status == "answered":
            return {**receipt.context["result"], "replayed": True}
        commands = _commands(receipt.context)
        if any(command["action"] not in tools for command in commands):
            raise AssistantToolError("Действие больше не опубликовано")
        if "states" in receipt.context:
            unchanged = _states(commands) == receipt.context["states"]
        else:  # Keep pre-existing saved single-action requests resumable.
            unchanged = _state(commands[0]["arguments"]) == receipt.context["state"]
        if not unchanged:
            raise AssistantToolError("Доска изменилась после просмотра; подготовьте новый просмотр")
        results = [_json(execute_tool(command["action"], actor, command["arguments"], confirmed=True))
                   for command in commands]
        result = results if "changes" in receipt.context["preview"] else results[0]
        response = {"request_id": request_id, "result": result, "replayed": False}
        receipt.context["result"] = response
        receipt.status = "answered"
        receipt.save(update_fields=["context", "status"])
        OwnerFeedbackEvent.objects.create(interaction=receipt, actor=actor, scope=AUDIT_KIND,
                                          payload={"kind": "applied", "run_url": run_url, "data": response})
        return response
