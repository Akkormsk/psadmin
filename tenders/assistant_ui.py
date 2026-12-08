import json
from functools import wraps
from urllib.parse import urlencode

from django.core import signing
from django.core.paginator import Paginator

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .agent_mode import ensure_engine_allowed
from .assistant_tools import AssistantToolError, execute_tool
from .assistant_conversations import add_assistant_message, clear_conversations, conversation_for_user, create_conversation, message_attachments, respond, serialize_conversation, serialize_debug_journal, serialize_messages, upload_attachment
from .services import TenderAIError
from .hermes_chat import dialogue_usage
from .hermes_transport import HermesError


def admin_required(view):
    @login_required
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not request.user.is_active or not request.user.is_superuser:
            return JsonResponse({"detail": "Ассистент доступен только администратору."}, status=403)
        return view(request, *args, **kwargs)
    return guarded


@admin_required
def console(request):
    return redirect("orders:home")


@admin_required
def conversations(request):
    from .models import OwnerInteraction
    items = OwnerInteraction.objects.filter(context__kind="assistant_conversation", context__owner_id=request.user.pk, status="open").order_by("-created_at", "-pk")
    page = Paginator(items, 30).get_page(request.GET.get("page"))
    return JsonResponse({"conversations": [serialize_conversation(item) for item in page],
                         "next_page": page.next_page_number() if page.has_next() else None})


@admin_required
def conversations_clear(request):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    try:
        return JsonResponse({"deleted": clear_conversations(request.user)})
    except ValueError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)


@admin_required
def conversation_new(request):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    context = {}
    for field in ("page", "label", "tender_id", "line_id"):
        if request.POST.get(field):
            context[field] = request.POST[field]
    try:
        conversation = create_conversation(request.user, request.POST.get("title", ""), context)
    except HermesError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    return JsonResponse({"conversation": serialize_conversation(conversation)}, status=201)


@admin_required
def conversation_detail(request, conversation_id):
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    messages = serialize_messages(conversation)
    return JsonResponse({"conversation": serialize_conversation(conversation), "messages": messages,
                         "usage": dialogue_usage(messages)})


@admin_required
def conversation_debug(request, conversation_id):
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    return JsonResponse({"debug_journal": serialize_debug_journal(conversation)})


_EXPORT_SALT = "assistant-conversation-export"


@admin_required
@require_POST
def conversation_link(request, conversation_id):
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    token = signing.dumps({"conversation_id": conversation.pk, "owner_id": request.user.pk}, salt=_EXPORT_SALT)
    path = reverse("assistant_conversation_export", args=[conversation.pk])
    response = JsonResponse({"url": request.build_absolute_uri(path) + "?" + urlencode({"token": token})})
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def conversation_export(request, conversation_id):
    from django.contrib.auth import get_user_model
    from .models import OwnerInteraction
    if request.user.is_authenticated and not request.user.is_superuser:
        return JsonResponse({"detail": "Ассистент доступен только администратору."}, status=403)
    try:
        data = signing.loads(request.GET.get("token", ""), salt=_EXPORT_SALT)
    except signing.BadSignature:
        data = None
    conversation = None
    if (isinstance(data, dict) and data.get("conversation_id") == conversation_id
            and get_user_model().objects.filter(pk=data.get("owner_id"), is_active=True, is_superuser=True).exists()):
        conversation = OwnerInteraction.objects.filter(
            pk=conversation_id, status="open", context__kind="assistant_conversation",
            context__owner_id=data.get("owner_id"),
        ).first()
    if conversation is None:
        response = JsonResponse({"detail": "Беседа не найдена"}, status=404)
    else:
        messages = serialize_messages(conversation)
        response = JsonResponse({
            "exported_at": timezone.now().isoformat(), "conversation": serialize_conversation(conversation),
            "messages": messages, "usage": dialogue_usage(messages),
            "debug_journal": serialize_debug_journal(conversation),
        }, json_dumps_params={"ensure_ascii": False})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


@admin_required
def conversation_message(request, conversation_id):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    try:
        payload = json.loads(request.body)
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Некорректное сообщение")
    message = payload.get("message", "") if isinstance(payload, dict) else ""
    attachment_ids = payload.get("attachment_ids", []) if isinstance(payload, dict) else []
    try:
        attachments = message_attachments(conversation, request.user, attachment_ids)
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    if not isinstance(message, str) or (not message.strip() and not attachments):
        return HttpResponseBadRequest("Введите сообщение")
    context = payload.get("context", {}) if isinstance(payload, dict) else {}
    try:
        messages = respond(conversation, request.user, message, context, attachments)
    except HermesError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    except TenderAIError as exc:
        add_assistant_message(conversation, str(exc))
        return JsonResponse({"messages": serialize_messages(conversation)})
    return JsonResponse({"messages": messages, "usage": dialogue_usage(messages)})


@admin_required
def conversation_attachment(request, conversation_id):
    if request.method != "POST":
        return JsonResponse({"detail": "POST required"}, status=400)
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    try:
        attachment = upload_attachment(conversation, request.user, request.FILES.get("file"))
    except ValueError as exc:
        return JsonResponse({"detail": str(exc)}, status=400)
    return JsonResponse({"attachment": {"id": attachment.pk, "name": attachment.name, "kind": attachment.kind}}, status=201)


@admin_required
def conversation_action_confirm(request, conversation_id, event_id):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    with transaction.atomic():
        conversation = conversation_for_user(request.user, conversation_id)
        if not conversation:
            return JsonResponse({"detail": "Беседа не найдена"}, status=404)
        conversation = type(conversation).objects.select_for_update().get(pk=conversation.pk)
        try:
            ensure_engine_allowed(conversation.engine_key)
        except HermesError as exc:
            return JsonResponse({"detail": str(exc)}, status=409)
        event = conversation.feedback_events.filter(pk=event_id).first()
        payload = event.payload if event else {}
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        if conversation.engine_key == "hermes" and conversation.context.get("hermes_turn", {}).get("state") in {"running", "unknown"}:
            return JsonResponse({"detail": "Дождитесь завершения или сверки запуска Hermes"}, status=409)
        if data.get("origin") == "external_mcp_action":
            from .assistant_action_requests import confirm_action
            try:
                receipt, replayed = confirm_action(request.user, conversation.pk, event_id,
                                                    accept=request.POST.get("accept") == "yes")
            except AssistantToolError as exc:
                return JsonResponse({"detail": str(exc)}, status=409)
            messages = serialize_messages(conversation)
            return JsonResponse({"messages": messages, "usage": dialogue_usage(messages),
                                 "receipt": receipt, "replayed": replayed})
        if conversation.engine_key == "hermes":
            return JsonResponse({"detail": "Недействительное подтверждение Hermes"}, status=409)
        from .assistant_agent import continue_after_cancellation, continue_after_confirmation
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
