"""Action proposals use the existing conversation, confirmation and executor.

MCP may prepare and inspect a request, never confirm one. No model loop.
"""
from copy import deepcopy
from contextlib import nullcontext
import hashlib
import json
from datetime import timedelta
from django.utils import timezone

from django.db import transaction

from .business_registry import (
    AssistantToolError, confirmation_arguments, execute_tool,
    published_business_actions, validate_tool_call, _reference_model, _reference_values,
)
from .models import OwnerFeedbackEvent, OwnerInteraction
from .model_call_policy import ModelCallDenied, forbid_model_calls

MARKER = "external_mcp_action"
CONFIRMATION_TTL = timedelta(minutes=30)


def _contract(tool):
    return _digest({key: tool[key] for key in ("id", "source", "input_schema", "read_only", "requires_confirmation", "model_effect", "mcp_direct_read")})


def _expired(event):
    return event.created_at + CONFIRMATION_TTL <= timezone.now()


def _json(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _digest(value):
    return hashlib.sha256(json.dumps(_json(value), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _conversation(actor, conversation_id):
    if not actor.is_active or not actor.is_superuser:
        raise AssistantToolError("Action access denied")
    conversation = OwnerInteraction.objects.select_for_update().filter(
        pk=conversation_id, status="open", context__kind="assistant_conversation",
        context__owner_id=actor.pk).first()
    if conversation is None:
        raise AssistantToolError("Conversation unavailable")
    return conversation


def _tool(actor, identifier):
    result = next((tool for tool in published_business_actions(actor) if tool["id"] == identifier), None)
    if result is None:
        raise AssistantToolError("Action unavailable")
    return result


def _reference_state(tool, arguments):
    # Hash declared referenced rows, never return raw fields. Shared executors
    # retain their own domain checks; indirect dependencies require review.
    selections = {}
    for key, declaration in tool["input_schema"].items():
        if not isinstance(declaration, dict) or not declaration.get("reference") or arguments.get(key) is None:
            continue
        model = _reference_model(declaration["reference"], arguments)
        ids = _reference_values(model, declaration, arguments[key])
        selections.setdefault(model, set()).update(ids)
    state = {}
    for model, ids in sorted(selections.items(), key=lambda item: item[0]._meta.label):
        rows = list(model._default_manager.select_for_update().filter(pk__in=ids).order_by("pk").values())
        if len(rows) != len(ids):
            raise AssistantToolError("Referenced records changed")
        state[model._meta.label] = _digest(rows)
    return state


def _receipt(conversation, request_id):
    return conversation.feedback_events.filter(scope="assistant_conversation", payload__kind="external_action_receipt",
                                                payload__data__request_id=request_id).first()


def _proposals(conversation):
    return conversation.feedback_events.filter(scope="assistant_conversation",
        payload__kind="confirmation_required", payload__data__origin=MARKER)


def _request(conversation, request_id):
    event = conversation.feedback_events.filter(pk=request_id, scope="assistant_conversation",
                    payload__kind="confirmation_required", payload__data__origin=MARKER).first()
    if event is None:
        raise AssistantToolError("Action request unavailable")
    return event


@transaction.atomic
def prepare_action(actor, conversation_id, identifier, arguments):
    conversation = _conversation(actor, conversation_id)
    tool = _tool(actor, identifier)
    if tool["mcp_direct_read"]:
        raise AssistantToolError("Direct read does not require confirmation")
    arguments = _json(deepcopy(arguments))
    validate_tool_call(identifier, actor, arguments)
    state = _reference_state(tool, arguments)
    contract = _contract(tool)
    previous = _proposals(conversation).order_by("-pk").first()
    if previous:
        data = previous.payload.get("data", {})
        if (not _expired(previous) and not _receipt(conversation, previous.pk)
                and data.get("tool_id") == identifier and data.get("arguments") == arguments
                and data.get("reference_state") == state and data.get("contract") == contract):
            result = {"request_id": previous.pk, "status": "waiting_confirmation"}
            if tool["model_effect"]:
                result["model_effect"] = tool["model_effect"]
            return result
    event = OwnerFeedbackEvent.objects.create(
        interaction=conversation, raw_text="Подтвердите выполнение действия.",
        scope="assistant_conversation", payload={"role": "assistant", "kind": "confirmation_required", "data": {
            "origin": MARKER, "tool_id": identifier, "arguments": arguments,
            "reference_state": state, "contract": contract,
            "action": {"name": tool["name"], "description": tool["description"] + (
                " После подтверждения: " + tool["model_effect"] if tool["model_effect"] else ""),
                       "arguments": confirmation_arguments(tool, arguments, include_empty=True)}}})
    result = {"request_id": event.pk, "status": "waiting_confirmation"}
    if tool["model_effect"]:
        result["model_effect"] = tool["model_effect"]
    return result


@transaction.atomic
def action_status(actor, conversation_id, request_id):
    conversation = _conversation(actor, conversation_id)
    _request(conversation, request_id)
    receipt = _receipt(conversation, request_id)
    if receipt:
        return receipt.payload["data"]
    if _expired(_request(conversation, request_id)):
        return {"request_id": request_id, "status": "expired"}
    if _proposals(conversation).filter(pk__gt=request_id).exists():
        return {"request_id": request_id, "status": "superseded"}
    return {"request_id": request_id, "status": "waiting_confirmation"}


@transaction.atomic
def confirm_action(actor, conversation_id, request_id, *, accept):
    conversation = _conversation(actor, conversation_id)
    event = _request(conversation, request_id)
    receipt = _receipt(conversation, request_id)
    if receipt:
        return receipt.payload["data"], True
    if _expired(event):
        raise AssistantToolError("Confirmation expired")
    if _proposals(conversation).filter(pk__gt=request_id).exists():
        raise AssistantToolError("Confirmation superseded")
    data = event.payload["data"]
    result = None
    if accept:
        tool = _tool(actor, data["tool_id"])
        if _contract(tool) != data["contract"]:
            raise AssistantToolError("Action contract changed")
        validate_tool_call(tool["id"], actor, data["arguments"])
        if _reference_state(tool, data["arguments"]) != data["reference_state"]:
            raise AssistantToolError("Referenced records changed; prepare a new request")
        try:
            with nullcontext() if tool["model_effect"] else forbid_model_calls():
                result = _json(execute_tool(tool["id"], actor, data["arguments"], confirmed=True))
        except ModelCallDenied as exc:
            raise AssistantToolError("Undeclared model call blocked") from exc
    response = {"request_id": request_id, "status": "completed" if accept else "cancelled",
                "result": result}
    OwnerFeedbackEvent.objects.create(interaction=conversation, actor=actor,
        raw_text="Действие выполнено." if accept else "Действие отменено.",
        scope="assistant_conversation", payload={"role": "assistant", "kind": "external_action_receipt",
                                                 "data": response})
    return response, False
