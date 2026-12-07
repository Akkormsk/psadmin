"""Protected, stateless MCP HTTP pilot. No public route or automatic startup.

The caller supplies an already restricted READ bridge and a private file
containing SHA-256 of a high-entropy bearer credential, not the credential.
Changing/removing that file revokes access on the next request.
"""
import hashlib
import hmac
import logging
from pathlib import Path
import re

from asgiref.sync import sync_to_async

from .assistant_mcp import build_mcp_read_server
from .assistant_tools import AssistantToolError

logger = logging.getLogger(__name__)


def build_mcp_http_app(bridge, *, credential_file, allowed_hosts,
                       max_request_bytes=16_384):
    if bridge.all_resources or bridge.actions:
        raise ValueError("Expanded MCP grants are not enabled for HTTP")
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
        try:
            await sync_to_async(bridge._actor, thread_sensitive=True)()
        except AssistantToolError:
            logger.info("MCP request denied: inactive or unauthorized actor")
            await Response(status_code=403, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return

        async def audited_send(message):
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message.get("headers", [])
                           if key.lower() != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store")]}
                logger.info("MCP HTTP response actor=%s status=%s", bridge.actor_id, message["status"])
            await send(message)

        await app(scope, receive, audited_send)

    return secured
