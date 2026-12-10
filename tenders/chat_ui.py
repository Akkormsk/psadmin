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

from core.external_agent_access import engine_id
from .agent_mode import ensure_engine_allowed, mode_state, create_with_mode, chat_operation
from .business_registry import AssistantToolError
from .chat_conversations import add_assistant_message, clear_conversations, conversation_for_user, create_conversation, message_attachments, respond, serialize_conversation, serialize_debug_journal, serialize_messages, upload_attachment
from .services import TenderAIError
from .chat_usage import dialogue_usage
from .chat_errors import ChatEngineError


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


def serialized_chat_write(view):
    @wraps(view)
    def guarded(request, *args, **kwargs):
        try:
            with chat_operation():
                return view(request, *args, **kwargs)
        except ChatEngineError as exc:
            return JsonResponse({"detail": str(exc)}, status=409)
    return guarded


@admin_required
@serialized_chat_write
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
        conversation = create_with_mode(request.user, request.POST.get("title", ""), context,
                                        request.POST.get("mode"))
    except ChatEngineError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    return JsonResponse({"conversation": serialize_conversation(conversation), **mode_state(request.user)}, status=201)


@admin_required
def conversation_detail(request, conversation_id):
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    messages = serialize_messages(conversation)
    return JsonResponse({"conversation": serialize_conversation(conversation), "messages": messages,
                         "usage": dialogue_usage(messages), **mode_state(request.user)})


@admin_required
@require_POST
@serialized_chat_write
def conversation_rename(request, conversation_id):
    title = request.POST.get("title", "").strip()
    if not title or len(title) > 120:
        return JsonResponse({"detail": "Название должно содержать от 1 до 120 символов."}, status=400)
    with transaction.atomic():
        conversation = conversation_for_user(request.user, conversation_id)
        if not conversation:
            return JsonResponse({"detail": "Беседа не найдена"}, status=404)
        conversation = type(conversation).objects.select_for_update().get(pk=conversation.pk)
        conversation.context = {**conversation.context, "title": title}
        conversation.save(update_fields=["context"])
    return JsonResponse({"conversation": serialize_conversation(conversation)})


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
@serialized_chat_write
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
    except ChatEngineError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    except TenderAIError as exc:
        add_assistant_message(conversation, str(exc))
        return JsonResponse({"messages": serialize_messages(conversation)})
    return JsonResponse({"messages": messages, "usage": dialogue_usage(messages)})


@admin_required
@serialized_chat_write
def conversation_attachment(request, conversation_id):
    if request.method != "POST":
        return JsonResponse({"detail": "POST required"}, status=400)
    conversation = conversation_for_user(request.user, conversation_id)
    if not conversation:
        return JsonResponse({"detail": "Беседа не найдена"}, status=404)
    try:
        ensure_engine_allowed(conversation.engine_key, request.user)
        if conversation.engine_key in {"openclaw", "timeweb"} or engine_id(conversation.engine_key) is not None:
            raise ChatEngineError("Этот агент в TEST поддерживает только текст.")
        attachment = upload_attachment(conversation, request.user, request.FILES.get("file"))
    except ChatEngineError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    except ValueError as exc:
        return JsonResponse({"detail": str(exc)}, status=400)
    return JsonResponse({"attachment": {"id": attachment.pk, "name": attachment.name, "kind": attachment.kind}}, status=201)


@admin_required
@serialized_chat_write
def conversation_action_confirm(request, conversation_id, event_id):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    with transaction.atomic():
        from django.contrib.auth import get_user_model
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
        conversation = conversation_for_user(request.user, conversation_id)
        if not conversation:
            return JsonResponse({"detail": "Беседа не найдена"}, status=404)
        conversation = type(conversation).objects.select_for_update().get(pk=conversation.pk)
        try:
            ensure_engine_allowed(conversation.engine_key, request.user)
        except ChatEngineError as exc:
            return JsonResponse({"detail": str(exc)}, status=409)
        if conversation.engine_key in {"openclaw", "timeweb"}:
            return JsonResponse({"detail": "Этот агент подключён только для чтения."}, status=409)
        event = conversation.feedback_events.filter(pk=event_id).first()
        payload = event.payload if event else {}
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        from core.assistant_learning import ORIGIN, confirm_proposal
        if data.get("origin") == ORIGIN:
            if (not request.is_secure() or engine_id(conversation.engine_key) is None
                    or conversation.context.get("external_turn") != "done"):
                return JsonResponse({"detail": "Подтверждение знания недоступно."}, status=409)
            if request.POST.get("accept") not in {"yes", "no"}:
                return JsonResponse({"detail": "Выберите принять или отклонить."}, status=400)
            try:
                receipt, replayed = confirm_proposal(conversation, request.user, event_id,
                    accept=request.POST["accept"] == "yes", edited_text=request.POST.get("knowledge_text"))
            except ValueError as exc:
                return JsonResponse({"detail": str(exc)}, status=409)
            messages = serialize_messages(conversation)
            return JsonResponse({"messages": messages, "usage": dialogue_usage(messages),
                                 "receipt": receipt, "replayed": replayed})
        if conversation.engine_key == "hermes" and conversation.context.get("hermes_turn", {}).get("state") in {"running", "unknown"}:
            return JsonResponse({"detail": "Дождитесь завершения или сверки запуска Hermes"}, status=409)
        if engine_id(conversation.engine_key) is not None:
            from .external_action_pilot import grant_for_conversation
            from .business_registry import tool_name
            identifier = data.get("tool_id")
            if (not request.is_secure() or conversation.context.get("external_turn") != "done"
                    or data.get("origin") != "external_mcp_action"
                    or not isinstance(identifier, str)
                    or grant_for_conversation(request.user, conversation, lock=True,
                                              action_name=tool_name("action:" + identifier)) is None):
                return JsonResponse({"detail": "Подтверждение внешнего действия недоступно."}, status=409)
        if data.get("origin") == "external_mcp_action":
            from .business_action_requests import confirm_action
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
    # Legacy owns continuation and task state. The shared HTTP adapter only dispatches.
    from legacy_agent.confirmation import confirm_legacy_action
    return confirm_legacy_action(request, conversation_id, event_id)
