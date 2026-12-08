"""Operator-selected chat engine. Never replay a turn with another agent."""
import os
from urllib.parse import urlsplit

from .hermes_transport import HermesError


def configured_mode():
    """TEST defaults to Hermes-only; existing PROD remains unchanged."""
    default = "hermes" if (os.getenv("PSADMIN_MANUAL_SYNC_UI") == "1"
                           or os.getenv("PSADMIN_HERMES_ENVIRONMENT") == "test") else "legacy"
    mode = os.getenv("PSADMIN_AGENT_MODE", default).strip().lower()
    if mode not in {"hermes", "legacy", "auto"}:
        raise HermesError("Недопустимый режим ассистента. Требуется решение владельца.")
    return mode


def hermes_mode_enabled():
    try:
        return configured_mode() in {"hermes", "auto"}
    except HermesError:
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
    mode = configured_mode()
    if mode != "auto":
        return mode
    return "hermes" if _hermes_ready(user) else "legacy"


def ensure_engine_allowed(engine_key):
    """Historical blank engine keys belong to Legacy, never to Hermes."""
    engine = engine_key or "legacy"
    mode = configured_mode()
    if engine not in {"hermes", "legacy"} or mode not in {engine, "auto"}:
        raise HermesError("Эта беседа принадлежит другому агенту. Откройте беседу выбранного агента.")
    return engine
