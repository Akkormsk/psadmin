"""External managed-agent Chat Completions; no local agent loop."""
import json
import time
import http.client
import socket
import ssl
from urllib.parse import urlsplit

from django.views.decorators.debug import sensitive_variables
from core.external_agent_access import configuration, public_ip, engine_id
from .chat_errors import ChatEngineError

MAX_REPLY = 2 * 1024 * 1024


def public_addresses(host):
    # Validate every answer, then use a pinned numerical IP for the actual connection.
    addresses = list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))
    if not addresses or not all(public_ip(address) for address in addresses):
        raise ValueError("non-public agent address")
    return sorted(addresses, key=lambda address: ':' in address)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, addresses):
        super().__init__(host, port=443, timeout=90, context=ssl.create_default_context())
        self.addresses = addresses
        self._create_connection = self._connect_pinned

    def _connect_pinned(self, address, timeout, source_address=None):
        # HTTPSConnection still verifies TLS and uses SNI for the original host.
        # No proxy, redirects, second DNS resolution of the hostname or POST retry.
        return socket.create_connection((self.addresses[0], 443), timeout, source_address)


def _number(value):
    return value if type(value) is int and value >= 0 else None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def parse_completion(data, duration_ms):
    choice = data["choices"][0]
    answer = choice["message"]["content"]
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("empty reply")
    usage = _mapping(data.get("usage"))
    prompt = _mapping(usage.get("prompt_tokens_details"))
    completion = _mapping(usage.get("completion_tokens_details"))
    metrics = {
        "duration_ms": duration_ms,
        "model": data.get("model") if isinstance(data.get("model"), str) else None,
        "response_id": data.get("id") if isinstance(data.get("id"), str) else None,
        "finish_reason": choice.get("finish_reason") if isinstance(choice.get("finish_reason"), str) else None,
        "input_tokens": _number(usage.get("prompt_tokens")),
        "output_tokens": _number(usage.get("completion_tokens")),
        "total_tokens": _number(usage.get("total_tokens")),
        "cache_read_tokens": _number(prompt.get("cached_tokens", usage.get("cache_read_input_tokens"))),
        "cache_write_tokens": _number(usage.get("cache_creation_input_tokens")),
        "reasoning_tokens": _number(completion.get("reasoning_tokens")),
        "actual_rub": None,
    }
    return answer, metrics


@sensitive_variables("config", "token", "headers")
def request_completion(config, messages):
    url, token, model = config
    target = urlsplit(url)
    payload = {"messages": messages, "stream": False}
    if model:
        payload["model"] = model
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    started = time.monotonic()
    connection = None
    try:
        connection = PinnedHTTPSConnection(target.hostname, public_addresses(target.hostname))
        connection.request("POST", target.path, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise ChatEngineError(f"Агент вернул HTTP {response.status}. Проверьте настройки API. Автоматического повтора нет.")
        raw = response.read(MAX_REPLY + 1)
        if len(raw) > MAX_REPLY:
            raise ValueError("oversized reply")
        return parse_completion(json.loads(raw), round((time.monotonic() - started) * 1000))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, http.client.HTTPException):
        raise ChatEngineError("Ответ агента не подтверждён. Автоматического повтора нет; откройте новую беседу.") from None
    finally:
        if connection is not None:
            connection.close()


def _debug(conversation, stage, input_data=None, output=None, error=""):
    from .models import OwnerFeedbackEvent
    from .chat_conversations import ASSISTANT_DEBUG_SCOPE
    OwnerFeedbackEvent.objects.create(interaction=conversation, raw_text="", scope=ASSISTANT_DEBUG_SCOPE,
        payload={"stage": stage, "input": input_data, "output": output, "error": error})


@sensitive_variables("config")
def respond_native(conversation, user, text, context=None, attachments=None):
    from .chat_conversations import _add_message, add_assistant_message, serialize_messages
    config = configuration(user, conversation.engine_key)
    if not config or engine_id(conversation.engine_key) != conversation.context.get("integration_id") or conversation.context.get("owner_id") != user.pk:
        raise ChatEngineError("Внешний агент недоступен для этой беседы.")
    if attachments:
        raise ChatEngineError("В тестовом режиме внешний агент поддерживает только текст.")
    state = dict(conversation.context)
    if state.get("external_turn") in {"running", "unknown"}:
        raise ChatEngineError("Предыдущий запрос внешнего агента не подтверждён. Откройте новую беседу.")
    if state.get("external_endpoint", config[0]) != config[0] or state.get("external_model", config[2]) != config[2]:
        raise ChatEngineError("Настройки агента изменены. Откройте новую беседу.")
    from django.utils import timezone
    from .external_action_pilot import grant_for_conversation, new_turn_ref, turn_digest
    previous_messages = serialize_messages(conversation)
    history = [{"role": m["role"], "content": m["text"]}
               for m in previous_messages
               if m["kind"] == "text" and m["role"] in {"user", "assistant"}]
    ref = new_turn_ref()
    state.update(external_turn_ref_digest=turn_digest(ref),
                 external_turn_started_at=timezone.now().isoformat())
    history.insert(0, {"role": "system", "content":
        "PSADMIN: текущая ссылка хода psadmin_turn_ref=" + ref +
        ". Передавай её во всех вызовах MCP (включая чтение и калькуляторы), если поле доступно. "
        "Это служебная метка журнала; не показывай пользователю."})
    if grant_for_conversation(user, conversation):
        receipts = [{"request_id": m["data"].get("request_id"), "status": m["data"].get("status")}
                    for m in previous_messages if m["kind"] == "external_action_receipt"][-10:]
        history[0]["content"] += (
            "\nПередавайте ссылку без изменений в ACTION, который готовит запись, и action_status. "
            "Не показывайте ссылку пользователю. Не утверждайте, что действие выполнено, "
            "если инструмент вернул waiting_confirmation: владелец подтверждает в PSADMIN. "
            "Не пытайтесь подтвердить сами. Результаты прежних подтверждений: " +
            json.dumps(receipts, ensure_ascii=False))
    from core.assistant_center import chat_settings
    extra = chat_settings(state["integration_id"])
    if extra:
        if history and history[0]["role"] == "system":
            history[0]["content"] += "\n\n" + extra
        else:
            history.insert(0, {"role": "system", "content": extra})
    from core.assistant_learning import learning_history, split_proposal, stage_proposal
    learned = learning_history(conversation)
    if learned:
        history[0]["content"] += "\n\n" + learned
    history.append({"role": "user", "content": text})
    state.update(external_turn="running", external_endpoint=config[0], external_model=config[2])
    conversation.context = state
    conversation.save(update_fields=["context"])
    _add_message(conversation, user, "user", text)
    _debug(conversation, "external.request", {"message_count": len(history), "stream": False})
    started = time.monotonic()
    try:
        answer, metrics = request_completion(config, history)
        metrics["integration_id"] = state["integration_id"]
        answer, proposal = split_proposal(answer)
        from django.db import transaction
        with transaction.atomic():
            add_assistant_message(conversation, answer or "Предложение знания требует подтверждения.", data={"external_usage": metrics})
            stage_proposal(conversation, user, proposal)
        _debug(conversation, "external.response", output=metrics)
    except Exception as exc:
        state["external_turn"] = "unknown"
        state.pop("external_turn_ref_digest", None)
        state.pop("external_turn_started_at", None)
        conversation.save(update_fields=["context"])
        _debug(conversation, "external.error", output={"duration_ms": round((time.monotonic() - started) * 1000)},
               error=str(exc) if isinstance(exc, ChatEngineError) else "Ответ внешнего агента не подтверждён")
        raise
    state["external_turn"] = "done"
    state.pop("external_turn_ref_digest", None)
    state.pop("external_turn_started_at", None)
    conversation.save(update_fields=["context"])
    return serialize_messages(conversation)
