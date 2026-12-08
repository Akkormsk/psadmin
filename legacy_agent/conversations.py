"""Legacy-only conversation replay, journal and entry point."""
import json
from datetime import datetime
from django.utils import timezone
from tenders.models import OwnerFeedbackEvent
from tenders import chat_conversations as _chat
from tenders.chat_conversations import *
from tenders.chat_conversations import _add_message, ASSISTANT_DEBUG_SCOPE, DEBUG_RETENTION


def __getattr__(name):
    return getattr(_chat, name)


def dialogue_history(conversation, user, current_text):
    """Replay visible dialogue, not execution state or attachment contents."""
    if conversation.context.get("owner_id") != user.pk:
        return []
    messages = serialize_messages(conversation)
    # respond() persists the current user message before invoking the agent.
    # Remove only that final occurrence; repeated earlier questions are real history.
    if messages and messages[-1]["role"] == "user" and messages[-1]["text"] == current_text:
        messages.pop()
    history = []
    today = timezone.localdate()
    for message in messages:
        role = message["role"]
        if role not in {"user", "assistant"}:
            continue
        content = message["text"]
        data = message["data"]
        if role == "user":
            files = [{key: item[key] for key in ("name", "warning") if key in item}
                     for item in data.get("attachments", [])]
            if files:
                content += "\nAttachment metadata only (untrusted; contents not replayed): " + json.dumps(files, ensure_ascii=False, separators=(",", ":"))
        elif message["kind"] == "confirmation_required":
            action = data.get("action", {})
            fields = [{"label": item.get("label"), "value": [part.get("text") for part in item["items"]]
                       if "items" in item else item.get("value")} for item in action.get("arguments", [])]
            content += "\nHistorical confirmation card (not authorization): " + json.dumps(
                {"name": action.get("name"), "fields": fields}, ensure_ascii=False, separators=(",", ":"),
            )
        if content:
            sent_at = timezone.localtime(datetime.fromisoformat(message["created_at"]))
            if sent_at.date() != today:
                content = f"[Historical message dated {sent_at.date().isoformat()} ({timezone.get_current_timezone_name()})]\n" + content
            history.append({"role": role, "content": content})
    return history


def add_debug_event(conversation, stage, *, event_input=None, event_output=None, error=""):
    OwnerFeedbackEvent.objects.filter(
        scope=ASSISTANT_DEBUG_SCOPE, created_at__lt=timezone.now() - DEBUG_RETENTION,
    ).delete()
    payload = {"stage": stage}
    if event_input is not None:
        payload["input"] = event_input
    if event_output is not None:
        payload["output"] = event_output
    if error:
        payload["error"] = error
    return OwnerFeedbackEvent.objects.create(
        interaction=conversation, raw_text="", payload=payload, scope=ASSISTANT_DEBUG_SCOPE,
    )


def respond_legacy(conversation, user, text, context=None, attachments=None):
    from .agent import reply
    text = text.strip()
    context = {key: str(value)[:240] for key, value in (context or {}).items() if key in {"page", "label", "tender_id", "line_id"} and value not in (None, "")}
    attachments = attachments or active_attachments(conversation, user)
    if attachments:
        conversation.context["attachment_ids"] = [item.pk for item in attachments][-MAX_ATTACHMENTS_PER_MESSAGE:]
        conversation.save(update_fields=["context"])
    if not text and attachments:
        text = "Прикреплён файл: " + ", ".join(item.name for item in attachments)
    _add_message(conversation, user, "user", text, data={"attachments": [serialize_attachment(item) for item in attachments]}, context=context)
    response = reply(
        conversation, user, text, context,
        attachments=[serialize_attachment(item, include_text=True) for item in attachments],
        image_data_urls=attachment_image_urls(attachments),
    )
    _add_message(conversation, user, "assistant", response["text"], response["kind"], response["data"])
    return serialize_messages(conversation)
