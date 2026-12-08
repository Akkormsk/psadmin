"""Protected, stateless MCP HTTP pilot. No public route or automatic startup.

The caller supplies an already restricted READ bridge and a private file
containing SHA-256 of a high-entropy bearer credential, not the credential.
Changing/removing that file revokes access on the next request.
"""
import asyncio
import hashlib
from time import monotonic
import hmac
import logging
from pathlib import Path
import re

from asgiref.sync import sync_to_async
from django.conf import settings

from .assistant_mcp import build_mcp_read_server
from .assistant_tools import AssistantToolError

logger = logging.getLogger(__name__)


def build_mcp_http_app(bridge, *, credential_file, allowed_hosts,
                       max_request_bytes=16_384, requests_per_minute=30):
    if bridge.all_resources or bridge.actions:
        database = settings.DATABASES["default"]
        if (not getattr(settings, "MCP_ISOLATED_FIXTURE", False)
                or database["ENGINE"] != "django.db.backends.sqlite3"
                or str(database["NAME"]) != "/tmp/psadmin-mcp-fixture.sqlite3"
                or len(settings.DATABASES) != 1):
            raise ValueError("Expanded MCP grants are only enabled in the isolated fixture database")
    if type(requests_per_minute) is not int or requests_per_minute < 1:
        raise ValueError("Invalid MCP request budget")
    active = False
    tokens = float(requests_per_minute)
    updated = monotonic()
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import Response

    hosts = tuple(allowed_hosts)
    if not hosts or any(not isinstance(host, str) or not host or "*" in host
                        or "/" in host or any(ch.isspace() for ch in host) for host in hosts):
        raise ValueError("Explicit MCP Host allowlist required")
    if type(max_request_bytes) is not int or max_request_bytes < 1024:
        raise ValueError("Invalid MCP request size limit")
    credential_file = Path(credential_file)
    app = build_mcp_read_server(bridge).streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        max_request_body_size=max_request_bytes,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(hosts), allowed_origins=[],
        ),
    )

    def credential_valid(token):
        if not 32 <= len(token) <= 256:
            return False
        try:
            with credential_file.open("r", encoding="ascii") as handle:
                digest = handle.read(128).strip()
        except (OSError, UnicodeError):
            return False
        return bool(re.fullmatch(r"[0-9a-f]{64}", digest)) and hmac.compare_digest(
            hashlib.sha256(token).hexdigest(), digest)

    async def secured(scope, receive, send):
        nonlocal active, tokens, updated
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        headers = scope.get("headers", [])
        auth = [value for key, value in headers if key.lower() == b"authorization"]
        host = [value for key, value in headers if key.lower() == b"host"]
        origin = [value for key, value in headers if key.lower() == b"origin"]
        if len(host) != 1 or host[0].decode("latin1") not in hosts:
            await Response(status_code=421)(scope, receive, send)
            return
        if origin:
            await Response(status_code=403)(scope, receive, send)
            return
        valid = (len(auth) == 1 and auth[0][:7].lower() == b"bearer "
                 and credential_valid(auth[0][7:]))
        if not valid:
            logger.info("MCP request denied: invalid credential")
            await Response(status_code=401, headers={"WWW-Authenticate": "Bearer",
                                                      "Cache-Control": "no-store"})(scope, receive, send)
            return
        # Stateless JSON-only transport deliberately does not offer a separate SSE
        # listening stream. MCP permits HTTP 405 for this optional GET endpoint.
        # A GET stream would otherwise occupy the only slot and block tool calls.
        if scope.get("method") == "GET":
            await Response(status_code=405, headers={"Allow": "POST, DELETE",
                                                      "Cache-Control": "no-store"})(scope, receive, send)
            return
        # One in-flight request and a shared token bucket per single worker.
        # Reject before scheduling any ORM work; retries cannot create an unbounded queue.
        now = monotonic()
        tokens = min(float(requests_per_minute), tokens + (now - updated) * requests_per_minute / 60)
        updated = now
        if active or tokens < 1:
            await Response(status_code=429, headers={"Retry-After": "2", "Cache-Control": "no-store"})(scope, receive, send)
            return
        tokens -= 1
        active = True

        async def audited_send(message):
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message.get("headers", [])
                           if key.lower() != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store")]}
                logger.info("MCP HTTP response actor=%s status=%s", bridge.actor_id, message["status"])
            await send(message)

        async def bounded_receive():
            return await asyncio.wait_for(receive(), timeout=5)

        try:
            try:
                await sync_to_async(bridge._actor, thread_sensitive=True)()
            except AssistantToolError:
                await Response(status_code=403, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
            await app(scope, bounded_receive, audited_send)
        finally:
            active = False

    return secured
