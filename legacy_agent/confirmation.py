"""Legacy-specific continuation after a confirmed or cancelled operation."""
from django.db import transaction
from django.http import JsonResponse
from tenders.agent_mode import ensure_engine_allowed
from tenders.business_registry import AssistantToolError, execute_tool
from tenders.chat_conversations import conversation_for_user, serialize_messages, add_assistant_message
from tenders.chat_errors import ChatEngineError
from tenders.services import TenderAIError


def confirm_legacy_action(request, conversation_id, event_id):
    with transaction.atomic():
        conversation = conversation_for_user(request.user, conversation_id)
        if not conversation:
            return JsonResponse({"detail": "Беседа не найдена"}, status=404)
        conversation = type(conversation).objects.select_for_update().get(pk=conversation.pk)
        try:
            if ensure_engine_allowed(conversation.engine_key) != "legacy":
                raise ChatEngineError("Беседа не принадлежит Legacy")
        except ChatEngineError as exc:
            return JsonResponse({"detail": str(exc)}, status=409)
        event = conversation.feedback_events.filter(pk=event_id).first()
        payload = event.payload if event else {}
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        if data.get("origin") == "external_mcp_action":
            return JsonResponse({"detail": "Запрос принадлежит MCP"}, status=409)
        from .agent import continue_after_cancellation, continue_after_confirmation
        used = list(conversation.context.get("confirmed_action_events", []))
        run = conversation.context.get("agent_run", {})
        waiting = run.get("waiting_confirmation", {})
        if (not event or payload.get("kind") != "confirmation_required" or event.pk in used
                or conversation.feedback_events.filter(pk__gt=event.pk).exists()
                or waiting.get("tool_id") != data.get("tool_id")
                or waiting.get("arguments") != data.get("arguments")
                or waiting.get("plan_version") != (run.get("plan") or {}).get("version")):
            return JsonResponse({"detail": "Подтверждение недействительно, устарело или уже использовано"}, status=409)
        used.append(event.pk)
        conversation.context["confirmed_action_events"] = used
        # Consume before execution under the same transaction: retries cannot
        # issue a second write even when the client repeats a click.
        conversation.save(update_fields=["context"])
        cancelled = request.POST.get("accept") != "yes"
        if cancelled:
            continuation = continue_after_cancellation(conversation, request.user, data["tool_id"])
            if continuation:
                add_assistant_message(conversation, continuation["text"], continuation["kind"], continuation["data"])
            return JsonResponse({"messages": serialize_messages(conversation)})
        else:
            try:
                result = execute_tool(data["tool_id"], request.user, data.get("arguments", {}), confirmed=True)
            except (KeyError, AssistantToolError) as exc:
                return JsonResponse({"detail": str(exc)}, status=400)
    try:
        continuation = continue_after_confirmation(conversation, request.user, data["tool_id"], result)
    except TenderAIError as exc:
        add_assistant_message(conversation, f"Действие выполнено, но продолжение задачи остановлено: {exc}")
        continuation = None
    if continuation:
        add_assistant_message(conversation, continuation["text"], continuation["kind"], continuation["data"])
    return JsonResponse({"messages": serialize_messages(conversation)})
