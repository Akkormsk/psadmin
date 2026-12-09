"""Owner-only TEST chat adapter to the native OpenClaw Gateway.

No local agent loop, provider calls, tool definitions or credential disclosure.
The gateway must be reachable through a separately provisioned private channel.
"""
import json
import os
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from uuid import uuid4

from django.conf import settings

from .chat_errors import ChatEngineError

MAX_REPLY = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def configuration():
    if not (os.getenv("PSADMIN_OPENCLAW_ENABLED") == "1"
            and os.getenv("PSADMIN_MANUAL_SYNC_UI") == "1"
            and os.getenv("PSADMIN_LOCAL_HERMES_RETIRED") == "1"
            and os.getenv("PSADMIN_EXTERNAL_MCP_ENABLED") == "1"
            and settings.DATABASES["default"].get("HOST") == "test-db"):
        return None
    url = os.getenv("PSADMIN_OPENCLAW_API_URL", "")
    token = os.getenv("PSADMIN_OPENCLAW_API_TOKEN", "")
    try:
        owner_id = int(os.getenv("PSADMIN_OPENCLAW_OWNER_ID", ""))
        parsed = urlsplit(url)
        if (owner_id <= 0 or len(token) < 32 or parsed.scheme != "http"
                or parsed.hostname != "127.0.0.1" or not parsed.port
                or parsed.path != "/v1/chat/completions" or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            return None
    except ValueError:
        return None
    return url, token, owner_id


def owner_enabled(user):
    config = configuration()
    return bool(config and user.is_active and user.is_superuser and user.pk == config[2])


def request_completion(config, session_id, text):
    url, token, _owner = config
    payload = {"model": "openclaw/default", "user": "psadmin-test:" + session_id,
               "messages": [{"role": "user", "content": text}], "stream": False}
    request = Request(url, data=json.dumps(payload).encode("utf-8"),
                      headers={"Authorization": "Bearer " + token,
                               "Content-Type": "application/json"},
                      method="POST")
    start = time.monotonic()
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=60) as response:
            raw = response.read(MAX_REPLY + 1)
            if len(raw) > MAX_REPLY:
                raise ValueError("oversized reply")
        data = json.loads(raw)
        answer = data["choices"][0]["message"]["content"]
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("empty reply")
        # OpenClaw/provider may not report true usage; never treat zero as measured.
        usage = data.get("usage") or {}
        metrics = {"duration_ms": round((time.monotonic() - start) * 1000)}
        for source, target in (("prompt_tokens", "input_tokens"),
                               ("completion_tokens", "output_tokens"),
                               ("total_tokens", "total_tokens")):
            value = usage.get(source)
            metrics[target] = value if type(value) is int and value > 0 else None
        return answer, metrics
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ChatEngineError("Ответ OpenClaw не подтверждён. Повтор автоматически не выполняется; начните новую беседу после проверки.") from exc


def respond_native(conversation, user, text, context=None, attachments=None):
    from .chat_conversations import _add_message, add_assistant_message, serialize_messages
    if not owner_enabled(user) or conversation.engine_key != "openclaw" or conversation.context.get("owner_id") != user.pk:
        raise ChatEngineError("OpenClaw недоступен для этой беседы.")
    if attachments:
        raise ChatEngineError("В тестовом режиме OpenClaw поддерживает только текст.")
    state = dict(conversation.context)
    if state.get("openclaw_turn") in ("running", "unknown"):
        raise ChatEngineError("Предыдущий ответ OpenClaw не подтверждён. Начните новую беседу после проверки.")
    session = state.get("openclaw_session") or uuid4().hex
    state.update(openclaw_session=session, openclaw_turn="running")
    conversation.context = state
    conversation.save(update_fields=["context"])
    _add_message(conversation, user, "user", text)
    try:
        answer, metrics = request_completion(configuration(), session, text)
        add_assistant_message(conversation, answer, data={"openclaw_usage": metrics})
    except Exception:
        state["openclaw_turn"] = "unknown"
        conversation.save(update_fields=["context"])
        raise
    state["openclaw_turn"] = "done"
    conversation.save(update_fields=["context"])
    return serialize_messages(conversation)
