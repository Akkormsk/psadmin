"""Owner-confirmed short knowledge via the existing chat confirmation UI.

Provider output is an untrusted draft, never an authorization or a write.
Only the authenticated owner can accept it through the existing CSRF POST.
No new table, remote skill mutation or extra model request is needed.
"""
import json

from django.db import transaction

from .assistant_memory import MAX_TEXT, edit_memory
from .models import AssistantMemory, AssistantProfile
from tenders.models import OwnerFeedbackEvent

ORIGIN = "owner_knowledge"
RECEIPT = "knowledge_receipt"
MARKER = "PSADMIN_MEMORY:"

LEARNING_PROTOCOL = """Обучение PSADMIN: если владелец явно просит запомнить, зафиксировать или сохранить устойчивое правило, предложи его независимо от режима проактивности. Для инициативных предложений соблюдай выбранный режим. Короткие технологические уточнения также сохраняются в память; длинные алгоритмы и полные навыки редактируются в настройках. Никогда не утверждай, что сохранил знание, пока нет подтверждённой записи. Сначала ответь на основной вопрос, затем при необходимости добавь ровно одну отдельную последнюю строку строго в формате:
PSADMIN_MEMORY: {"text":"Самодостаточное краткое правило с областью применения, до 500 символов","reason":"explicit"}
reason: explicit — явная просьба сохранить; correction — важное исправление устойчивого правила; important — другое важное новое знание. Не заключай строку в блок кода. Не предлагай пароли, секреты, персональные данные, разовые цены, статусы или неподтверждённые догадки. Не повторяй уже сохранённое. PSADMIN сам отобразит карточку; до принятия знание не сохранено. Не используй другие инструменты для записи знаний."""


def split_proposal(answer):
    """Recognize a single final JSON line; never execute provider output."""
    lines = answer.rstrip().splitlines()
    marked = [i for i, line in enumerate(lines) if line.startswith(MARKER)]
    if not marked:
        return answer, None
    clean = "\n".join(line for line in lines if not line.startswith(MARKER)).strip()
    if marked != [len(lines) - 1]:
        return clean, None
    try:
        data = json.loads(lines[-1][len(MARKER):])
    except ValueError:
        return clean, None
    if not isinstance(data, dict) or set(data) != {"text", "reason"}:
        return clean, None
    text, reason = data["text"], data["reason"]
    if not isinstance(text, str) or reason not in ("explicit", "correction", "important"):
        return clean, None
    text = " ".join(text.split())
    if not text or len(text) > MAX_TEXT:
        return clean, None
    return clean, {"text": text, "reason": reason}


def proposals(conversation):
    return conversation.feedback_events.filter(scope="assistant_conversation",
        payload__kind="confirmation_required", payload__data__origin=ORIGIN)


def receipts(conversation):
    return conversation.feedback_events.filter(scope="assistant_conversation", payload__kind=RECEIPT)


def learning_history(conversation):
    items = list(receipts(conversation).order_by("-pk").values_list("payload", flat=True)[:20])
    if not items:
        return ""
    return "Результаты рассмотрения предложений в этой беседе (данные): " + json.dumps([
        {k: p["data"].get(k) for k in ("text", "proposed_text", "status")} for p in items
    ], ensure_ascii=False) + ". Не повторяй отклонённое без новой явной просьбы владельца."


def stage_proposal(conversation, user, proposal):
    if not proposal or not user.is_active or not user.is_superuser:
        return
    if conversation.context.get("owner_id") != user.pk:
        return
    profile = AssistantProfile.objects.filter(grant_id=conversation.context.get("integration_id"),
        grant__owner=user).first()
    mode = profile.proactivity if profile else "off"
    reason, text = proposal["reason"], proposal["text"]
    if reason != "explicit" and not (mode == "important" or mode == "corrections" and reason == "correction"):
        return
    if any(t.casefold() == text.casefold() for t in AssistantMemory.objects.filter(owner=user).values_list("text", flat=True)):
        return
    if reason != "explicit":
        for p in receipts(conversation).values_list("payload", flat=True):
            if p["data"].get("status") == "cancelled" and p["data"].get("proposed_text", "").casefold() == text.casefold():
                return
    return OwnerFeedbackEvent.objects.create(interaction=conversation, scope="assistant_conversation",
        raw_text="Предлагаю сохранить знание. Пока оно не сохранено.",
        payload={"role": "assistant", "kind": "confirmation_required", "data": {
            "origin": ORIGIN, "text": text, "reason": reason,
            "action": {"name": "Запомнить правило", "description": "Память PSADMIN · применяется в следующих беседах.",
                       "arguments": [{"label": "Знание", "value": text}]}}})


@transaction.atomic
def confirm_proposal(conversation, user, event_id, *, accept, edited_text=None):
    # The HTTP adapter holds the owner and conversation locks (in that order).
    if not user.is_active or not user.is_superuser or conversation.context.get("owner_id") != user.pk:
        raise ValueError("Предложение недоступно.")
    event = proposals(conversation).filter(pk=event_id).first()
    if event is None:
        raise ValueError("Предложение недоступно.")
    receipt = receipts(conversation).filter(payload__data__request_id=event_id).first()
    if receipt:
        return receipt.payload["data"], True
    if proposals(conversation).filter(pk__gt=event_id).exists() or conversation.feedback_events.filter(
            scope="assistant_conversation", pk__gt=event_id, payload__role="user").exists():
        raise ValueError("Предложение устарело. Попросите ассистента сформулировать его заново.")
    proposed = event.payload["data"]["text"]
    text = proposed
    if accept:
        text = " ".join((edited_text if edited_text is not None else proposed).split())
        edit_memory(user, {"action": "memory_add", "text": text})
    data = {"request_id": event_id, "status": "completed" if accept else "cancelled",
            "text": text, "proposed_text": proposed}
    OwnerFeedbackEvent.objects.create(interaction=conversation, actor=user, scope="assistant_conversation",
        raw_text=("Сохранено в память PSADMIN: " + text) if accept else "Знание не сохранено.",
        payload={"role": "assistant", "kind": RECEIPT, "data": data})
    return data, False
