"""Managed Timeweb Chat Completions: no local agent loop or tools."""
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

from django.views.decorators.debug import sensitive_variables
from core.timeweb_access import configuration
from .chat_errors import ChatEngineError

MAX_REPLY = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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


@sensitive_variables("config", "token", "request")
def request_completion(config, messages):
    url, token = config
    # Omit model/temperature/token overrides; panel configuration is authoritative.
    payload = {"messages": messages, "stream": False}
    request = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                      method="POST")
    started = time.monotonic()
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=90) as response:
            raw = response.read(MAX_REPLY + 1)
        if len(raw) > MAX_REPLY:
            raise ValueError("oversized reply")
        return parse_completion(json.loads(raw), round((time.monotonic() - started) * 1000))
    except HTTPError as exc:
        raise ChatEngineError(f"Timeweb вернул HTTP {exc.code}. Проверьте настройки агента. Автоматического повтора нет.") from None
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ChatEngineError("Ответ Timeweb не подтверждён. Автоматического повтора нет; откройте новую беседу.") from None


def _debug(conversation, stage, input_data=None, output=None, error=""):
    from .models import OwnerFeedbackEvent
    from .chat_conversations import ASSISTANT_DEBUG_SCOPE
    OwnerFeedbackEvent.objects.create(interaction=conversation, raw_text="", scope=ASSISTANT_DEBUG_SCOPE,
        payload={"stage": stage, "input": input_data, "output": output, "error": error})


@sensitive_variables("config")
def respond_native(conversation, user, text, context=None, attachments=None):
    from .chat_conversations import _add_message, add_assistant_message, serialize_messages
    config = configuration(user)
    if not config or conversation.engine_key != "timeweb" or conversation.context.get("owner_id") != user.pk:
        raise ChatEngineError("Timeweb недоступен для этой беседы.")
    if attachments:
        raise ChatEngineError("В тестовом режиме Timeweb поддерживает только текст.")
    state = dict(conversation.context)
    if state.get("timeweb_turn") in {"running", "unknown"}:
        raise ChatEngineError("Предыдущий запрос Timeweb не подтверждён. Откройте новую беседу.")
    if state.get("timeweb_endpoint", config[0]) != config[0]:
        raise ChatEngineError("Агент Timeweb изменён. Откройте новую беседу.")
    history = [{"role": m["role"], "content": m["text"]}
               for m in serialize_messages(conversation)
               if m["kind"] == "text" and m["role"] in {"user", "assistant"}]
    history.append({"role": "user", "content": text})
    state.update(timeweb_turn="running", timeweb_endpoint=config[0])
    conversation.context = state
    conversation.save(update_fields=["context"])
    _add_message(conversation, user, "user", text)
    _debug(conversation, "timeweb.request", {"message_count": len(history), "stream": False})
    started = time.monotonic()
    try:
        answer, metrics = request_completion(config, history)
        add_assistant_message(conversation, answer, data={"timeweb_usage": metrics})
        _debug(conversation, "timeweb.response", output=metrics)
    except Exception as exc:
        state["timeweb_turn"] = "unknown"
        conversation.save(update_fields=["context"])
        _debug(conversation, "timeweb.error", output={"duration_ms": round((time.monotonic() - started) * 1000)},
               error=str(exc) if isinstance(exc, ChatEngineError) else "Timeweb response not confirmed")
        raise
    state["timeweb_turn"] = "done"
    conversation.save(update_fields=["context"])
    return serialize_messages(conversation)
