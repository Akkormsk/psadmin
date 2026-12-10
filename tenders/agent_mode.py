"""Operator-selected chat engine. Never replay a turn with another agent."""
import os
from contextlib import contextmanager
from uuid import uuid4

from django.db import transaction
from urllib.parse import urlsplit

from .chat_errors import ChatEngineError


MODES = {"hermes", "legacy", "auto", "openclaw"}


def openclaw_available():
    from .openclaw_chat import configuration
    return configuration() is not None


def switching_enabled():
    from mysite.external_mcp import _enabled
    return _enabled() or os.getenv("PSADMIN_MANUAL_SYNC_UI") == "1" or os.getenv("PSADMIN_HERMES_ENVIRONMENT") == "test"


def configured_mode(user=None):
    """Persisted TEST choice takes precedence over the startup default."""
    if os.getenv("PSADMIN_LOCAL_HERMES_RETIRED") == "1":
        from core.external_agent_access import available_modes
        from .models import ChatEngineControl
        saved = ChatEngineControl.objects.filter(pk=1).values_list("mode", flat=True).first()
        if saved in available_modes(user):
            return saved
        if saved == "openclaw" and openclaw_available():
            return "openclaw"
        return "legacy"
    default = "hermes" if switching_enabled() else "legacy"
    mode = os.getenv("PSADMIN_AGENT_MODE", default).strip().lower()
    if switching_enabled():
        from .models import ChatEngineControl
        saved = ChatEngineControl.objects.filter(pk=1).values_list("mode", flat=True).first()
        if saved:
            mode = saved
    if mode not in MODES or mode == "openclaw":
        raise ChatEngineError("Недопустимый режим ассистента. Требуется решение владельца.")
    return mode


def hermes_mode_enabled():
    try:
        return configured_mode() in {"hermes", "auto"}
    except ChatEngineError:
        return False


def _hermes_ready(user):
    """Only a bounded, non-inference health check before selecting a NEW chat."""
    from .hermes_chat import owner_enabled
    from .hermes_transport import _NoRedirect
    from urllib.request import build_opener, Request
    if not owner_enabled(user):
        return False
    if not all(os.getenv(k, "").strip() for k in (
            "PSADMIN_HERMES_API_KEY", "PSADMIN_HERMES_PROFILE_ID",
            "PSADMIN_HERMES_BILLING_MODEL")):
        return False
    try:
        url = urlsplit(os.getenv("PSADMIN_HERMES_API_URL", ""))
        # The currently authorized pilot is a private local gateway.
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"}
                or url.path != "/v1/responses" or url.username or url.password
                or url.query or url.fragment):
            return False
        with build_opener(_NoRedirect()).open(
                Request(f"{url.scheme}://{url.netloc}/health"), timeout=2) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def new_engine(user):
    mode = configured_mode(user)
    if mode == "openclaw":
        from .openclaw_chat import owner_enabled
        if not owner_enabled(user):
            raise ChatEngineError("OpenClaw недоступен.")
    if mode != "auto":
        return mode
    return "hermes" if _hermes_ready(user) else "legacy"


def ensure_engine_allowed(engine_key, user=None):
    """Historical blank engine keys belong to Legacy, never to Hermes."""
    engine = engine_key or "legacy"
    mode = configured_mode(user)
    from core.external_agent_access import engine_id, configuration
    if engine_id(engine) is not None:
        if mode == engine and configuration(user, engine):
            return engine
        raise ChatEngineError("Эта интеграция недоступна или выбран другой агент.")
    if engine not in {"hermes", "legacy", "openclaw"} or (engine == "openclaw" and mode != engine) or mode not in {engine, "auto"}:
        raise ChatEngineError("Эта беседа принадлежит другому агенту. Откройте беседу выбранного агента.")
    return engine


def mode_state(user=None):
    from core.external_agent_access import available_modes
    modes = ["legacy"]
    if openclaw_available():
        modes.append("openclaw")
    external = available_modes(user) if os.getenv("PSADMIN_LOCAL_HERMES_RETIRED") == "1" else {}
    modes.extend(external)
    if len(modes) > 1:
        state = {"mode": configured_mode(user), "switchable": True, "available_modes": modes}
        if external:
            state["mode_labels"] = external
        return state
    return {"mode": configured_mode(user), "switchable": switching_enabled()
            and os.getenv("PSADMIN_LOCAL_HERMES_RETIRED") != "1"}


def _locked_control():
    from .models import ChatEngineControl
    return ChatEngineControl.objects.select_for_update().get_or_create(pk=1)[0]


@contextmanager
def chat_operation():
    """Serialize TEST chat writes without holding a transaction during model/MCP calls."""
    if not switching_enabled():
        yield
        return
    from .models import ChatEngineControl
    token = uuid4().hex
    with transaction.atomic():
        control = _locked_control()
        if control.busy_token:
            raise ChatEngineError("Другая операция чата ещё выполняется.")
        control.busy_token = token
        control.save(update_fields=["busy_token"])
    try:
        yield
    finally:
        ChatEngineControl.objects.filter(pk=1, busy_token=token).update(busy_token="")


@transaction.atomic
def create_with_mode(user, title, context, requested=None):
    from .chat_conversations import create_conversation
    from .models import OwnerInteraction
    if requested == "openclaw":
        from .openclaw_chat import owner_enabled
        if not owner_enabled(user):
            raise ChatEngineError("OpenClaw недоступен.")
    from core.external_agent_access import engine_id, configuration
    external = engine_id(requested) is not None
    if external:
        if os.getenv("PSADMIN_LOCAL_HERMES_RETIRED") != "1" or not configuration(user, requested):
            raise ChatEngineError("Настройте API интеграции в разделе Настройки ассистента → Интеграции.")
    if requested not in (None, "legacy", "openclaw") and not external and os.getenv("PSADMIN_LOCAL_HERMES_RETIRED") == "1":
        raise ChatEngineError("Этот режим недоступен.")
    if requested is not None and (not switching_enabled() or (requested not in MODES and not external)):
        raise ChatEngineError("Выбор этого режима недоступен.")
    if switching_enabled():
        control = _locked_control()
        if control.busy_token:
            raise ChatEngineError("Дождитесь завершения текущей операции чата.")
        if requested is not None:
            if OwnerInteraction.objects.filter(engine_key="hermes",
                    context__kind="assistant_conversation",
                    context__hermes_turn__state__in=["running", "unknown"]).exists():
                raise ChatEngineError("Сначала завершите или сверьте предыдущий запуск Hermes.")
            control.mode = requested
            control.save(update_fields=["mode"])
    return create_conversation(user, title, context)
