"""Environment-scoped provider-neutral external access; no model or direct write executor.

Each separately issued bearer is matched to a server-configured SHA-256 digest,
expiry, active owner and explicit tool grant. No agent-supplied identity.
Existing isolated /mcp fixture remains separate. No credential configured = closed.
"""
import hashlib
import hmac
import json
import os
import re
import time
from threading import BoundedSemaphore, Lock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.http import HttpResponse

from .mcp_transport import dispatch_mcp

HOST = "test.admin.psodin.ru"
PROD_HOST = "admin.psodin.ru"


def public_host():
    return PROD_HOST if os.getenv("PSADMIN_EXTERNAL_MCP_ENVIRONMENT") == "production" else HOST
PATH = "/mcp/business"
MAX_BODY = 32768
MAX_RESPONSE = 2 * 1024 * 1024
_BUSY = BoundedSemaphore(1)
_RATE_LOCK = Lock()
_RATE = {}


def _response(status, body=b"", headers=None):
    response = HttpResponse(body, status=status, headers=headers or {})
    response["Cache-Control"] = "no-store"
    return response


def _enabled():
    if os.getenv("PSADMIN_EXTERNAL_MCP_ENABLED") != "1":
        return False
    db = settings.DATABASES["default"].get("HOST")
    environment = os.getenv("PSADMIN_EXTERNAL_MCP_ENVIRONMENT", "test")
    if environment == "production":
        return db == "db"
    return environment == "test" and db == "test-db" and os.getenv("PSADMIN_MANUAL_SYNC_UI") == "1"


def _grant(auth):
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43,128}", auth):
        return None
    digest = hashlib.sha256(auth[7:].encode("ascii")).hexdigest()
    from core.models import ExternalMCPGrant
    from django.utils import timezone
    from django.db import DatabaseError
    try:
        managed = ExternalMCPGrant.objects.filter(digest=digest).first()
    except DatabaseError:
        return None
    if managed is not None:
        from core.mcp_access import external_action_catalogue, effective_tools
        actions = external_action_catalogue(managed.owner)
        tools = managed.tools
        if (managed.revoked_at is not None or (managed.expires_at is not None and managed.expires_at <= timezone.now())
                or not isinstance(tools, list) or not 1 <= len(tools) <= 128
                or any(not isinstance(t, str) or (t not in actions and not re.fullmatch(r"read_[A-Za-z0-9_]{1,100}", t)) for t in tools)):
            return None
        allowed = effective_tools(managed, actions)
        if any(name.startswith("read_") for name in allowed):
            allowed |= {"describe_read"}
        if any(name in allowed and not t["mcp_direct_read"] for name, t in actions.items()):
            allowed |= {"action_status"}
        return digest, managed.owner_id, allowed
    # Environment-supplied pilot bearers must never grant PROD access.
    if os.getenv("PSADMIN_EXTERNAL_MCP_ENVIRONMENT") == "production":
        return None
    # Compatibility for existing operator-issued TEST pilot grants.
    try:
        raw = os.environ.get("PSADMIN_EXTERNAL_MCP_GRANTS", "")
        if len(raw) > 65536:
            return None
        grants = json.loads(raw)
        if not isinstance(grants, dict) or not 1 <= len(grants) <= 20:
            return None
        matches = [v for k, v in grants.items()
                   if re.fullmatch(r"[0-9a-f]{64}", k) and hmac.compare_digest(k, digest)]
        if len(matches) != 1:
            return None
        grant = matches[0]
        if not isinstance(grant, dict) or set(grant) != {"owner_id", "expires_at", "tools"}:
            return None
        actor, expires, tools = grant["owner_id"], grant["expires_at"], grant["tools"]
        if (type(actor) is not int or actor <= 0 or type(expires) is not int
                or expires <= time.time()
                or not isinstance(tools, list) or not 1 <= len(tools) <= 128
                or any(not isinstance(t, str) or not re.fullmatch(r"read_[A-Za-z0-9_]{1,100}", t)
                       for t in tools)):
            return None
        return digest, actor, frozenset(tools) | {"describe_read"}
    except (ValueError, TypeError, KeyError):
        return None


def _rate_ok(digest):
    # Per worker, bounded state and a burst of 30. No queue for ORM work.
    now = time.monotonic()
    with _RATE_LOCK:
        for key, (_, timestamp) in list(_RATE.items()):
            if now - timestamp > 120:
                _RATE.pop(key, None)
        if digest not in _RATE and len(_RATE) >= 20:
            return False
        tokens, timestamp = _RATE.get(digest, (30.0, now))
        tokens = min(30.0, tokens + (now - timestamp) * 0.5)
        _RATE[digest] = (max(0.0, tokens - 1), now)
        return tokens >= 1


class ExternalMCPMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path != PATH:
            return self.get_response(request)
        host = public_host()
        if not _enabled() or request.get_host() != host or not request.is_secure():
            return _response(404)
        if request.META.get("QUERY_STRING") or request.headers.get("Origin"):
            return _response(403)
        grant = _grant(request.headers.get("Authorization", ""))
        if grant is None:
            return _response(401, headers={"WWW-Authenticate": "Bearer"})
        digest, actor_id, allowed = grant
        from tenders.mcp_bridge import MCPReadBridge
        from tenders.business_registry import AssistantToolError
        if any(name.startswith("action_") for name in allowed):
            from tenders.external_action_pilot import ExternalActionBridge
            bridge = ExternalActionBridge(actor_id=actor_id, digest=digest, allowed_tools=allowed)
        else:
            bridge = MCPReadBridge(actor_id=actor_id, scopes={}, all_resources=True,
                                   actions=False, allowed_tools=allowed)
        try:
            bridge._actor()
        except AssistantToolError:
            return _response(403)
        if request.method == "GET":
            return _response(405, headers={"Allow": "POST, DELETE"})
        if request.method not in {"POST", "DELETE"}:
            return _response(405, headers={"Allow": "POST, DELETE"})
        length = request.META.get("CONTENT_LENGTH", "")
        if request.method == "POST" and not length:
            return _response(411)
        if length and (not length.isascii() or not length.isdecimal()
                       or len(length) > 8 or int(length) > MAX_BODY):
            return _response(413)
        if not _rate_ok(digest) or not _BUSY.acquire(blocking=False):
            return _response(429, headers={"Retry-After": "2"})
        try:
            body = request.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                return _response(413)
            headers = {k: request.headers[k] for k in
                       ("Accept", "Content-Type", "MCP-Protocol-Version", "Mcp-Session-Id")
                       if k in request.headers}
            headers["Host"] = host
            from core.mcp_correlation import JournalBridge, verified_conversation_id
            conversation_id = None
            try:
                call = json.loads(body)
                if isinstance(call, dict) and call.get("method") == "tools/call":
                    params = call.get("params") or {}
                    args = params.get("arguments") or {} if isinstance(params, dict) else {}
                    if isinstance(args, dict):
                        conversation_id = verified_conversation_id(digest, args.get("psadmin_turn_ref"))
            except (ValueError, TypeError, UnicodeError):
                pass
            started = time.monotonic()
            status, data, reply = async_to_sync(dispatch_mcp)(JournalBridge(bridge), host, request.method, body, headers)
            from core.mcp_journal import record_call
            if len(data) > MAX_RESPONSE:
                record_call(digest, body, 502, b'', round((time.monotonic() - started) * 1000), conversation_id=conversation_id)
                return _response(502)
            record_call(digest, body, status, data, round((time.monotonic() - started) * 1000), conversation_id=conversation_id)
            return _response(status, data, {k: v for k, v in reply.items() if k.lower() in
                {"content-type", "mcp-protocol-version", "mcp-session-id", "retry-after", "allow"}})
        except Exception:
            return _response(503)
        finally:
            _BUSY.release()
