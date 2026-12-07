"""Private TEST-only MCP on the existing web worker, using the official SDK.

The dedicated Hermes process shares only TEST web's network namespace. No
public route, extra Django worker, database credentials or apply tool.
"""
import hmac
import json
import time
import os
import re
from threading import BoundedSemaphore

from asgiref.sync import async_to_sync
from django.http import HttpResponse
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

_BUSY = BoundedSemaphore(1)
_HOST = "127.0.0.1:8000"


def _response(status, body=b"", headers=None):
    response = HttpResponse(body, status=status, headers=headers or {})
    response["Cache-Control"] = "no-store"
    return response


def _actor_id():
    value = os.getenv("PSADMIN_HERMES_PILOT_OWNER_ID", "")
    if not re.fullmatch(r"[1-9][0-9]{0,12}", value):
        raise ValueError("Missing TEST owner")
    return int(value)


def _grant(actor_id):
    from tenders.assistant_mcp import MCPReadBridge, model_read_payload, HERMES_READ_RESULT_BYTES
    from tenders.assistant_tools import (AssistantToolError, available_resources,
                                         published_business_actions, tool_name)
    from tenders.models import OwnerInteraction

    class RunBoundBridge(MCPReadBridge):
        def _allowed(self, actor):
            return frozenset(["describe_read", "action_status"] +
                [tool_name("read:" + r["id"]) for r in available_resources(actor)] +
                [tool_name("action:" + t["id"]) for t in published_business_actions(actor)
                 if not t["model_effect"]])

        def list_tools(self):
            actor = self._actor()
            self.allowed_tools = self._allowed(actor)
            return super().list_tools()

        @transaction.atomic
        def call_tool(self, name, arguments):
            actor = self._actor()
            # Lock while executing, so completion/clear cannot race the scope.
            items = list(OwnerInteraction.objects.select_for_update().filter(
                engine_key="hermes", status="open", context__kind="assistant_conversation",
                context__owner_id=actor.pk, context__hermes_turn__state="running")[:2])
            if len(items) != 1:
                raise AssistantToolError("No active owner turn")
            item = items[0]
            from django.utils.dateparse import parse_datetime
            started = parse_datetime(item.context["hermes_turn"].get("started_at", ""))
            if not started or timezone.now() - started > __import__("datetime").timedelta(minutes=5):
                raise AssistantToolError("Owner turn expired")
            # The trusted private profile is single-owner, single-run; the
            # model cannot choose its own actor, conversation or tool grant.
            self.conversation_id = item.pk
            self.allowed_tools = self._allowed(actor)
            before = time.monotonic()
            result = None
            status = "rejected"
            try:
                # Savepoint rolls back an exception from business execution
                # without preventing a numeric diagnostic receipt.
                with transaction.atomic():
                    result = super().call_tool(name, arguments)
                status = "ok"
                return result
            finally:
                payload = model_read_payload(result) if name.startswith("read_") else result
                size = len(json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8")) if result is not None else 0
                if name.startswith("read_") and size > HERMES_READ_RESULT_BYTES:
                    status = "read_result_budget"
                item.refresh_from_db(fields=["context"])
                state = item.context["hermes_turn"]
                calls = state.setdefault("mcp_calls", [])
                if len(calls) < 100:
                    calls.append({"name": name, "duration_ms": round((time.monotonic()-before)*1000),
                                  "result_bytes": size, "status": status})
                item.save(update_fields=["context"])

    return RunBoundBridge(actor_id=actor_id, scopes={}, all_resources=True,
                          conversation_id=0, actions=True)


async def _dispatch(actor_id, method, body, headers):
    import httpx2
    from mcp.server.transport_security import TransportSecuritySettings
    from tenders.assistant_mcp import build_mcp_read_server, HERMES_READ_RESULT_BYTES

    app = build_mcp_read_server(_grant(actor_id), read_result_limit=HERMES_READ_RESULT_BYTES).streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        max_request_body_size=32768, transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[_HOST], allowed_origins=[]))
    # One fresh stateless SDK application per request; its native lifespan
    # starts/stops its task group. No homemade JSON-RPC implementation.
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url="http://" + _HOST, trust_env=False) as client:
            reply = await client.request(method, "/mcp", content=body, headers=headers)
            return reply.status_code, reply.content, dict(reply.headers)


class HermesPrivateMCPMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path != "/_hermes/mcp":
            return self.get_response(request)
        if (os.getenv("PSADMIN_HERMES_ENVIRONMENT") != "test"
                or os.getenv("PSADMIN_HERMES_CHAT_ENABLED") != "1"
                or os.getenv("PSADMIN_HERMES_PILOT_READY") != "1"
                or request.META.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"}
                or request.META.get("HTTP_HOST") != _HOST):
            return _response(404)
        if request.META.get("QUERY_STRING") or request.headers.get("Origin"):
            return _response(403)
        key = os.getenv("PSADMIN_HERMES_MCP_KEY", "")
        supplied = request.headers.get("Authorization", "")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", key)
                or not hmac.compare_digest(supplied, "Bearer " + key)):
            return _response(401, headers={"WWW-Authenticate": "Bearer"})
        if request.method == "GET":
            return _response(405, headers={"Allow": "POST, DELETE"})
        if request.method not in {"POST", "DELETE"}:
            return _response(405)
        length = request.META.get("CONTENT_LENGTH", "")
        if request.method == "POST" and not length:
            return _response(411)
        if length and (not length.isascii() or not length.isdecimal()
                       or len(length) > 8 or int(length) > 32768):
            return _response(413)
        if not _BUSY.acquire(blocking=False):
            return _response(429, headers={"Retry-After": "2"})
        try:
            body = request.read(32769)
            if len(body) > 32768:
                return _response(413)
            headers = {k: request.headers[k] for k in
                       ("Accept", "Content-Type", "MCP-Protocol-Version", "Mcp-Session-Id")
                       if k in request.headers}
            headers["Host"] = _HOST
            status, data, result = async_to_sync(_dispatch)(_actor_id(), request.method, body, headers)
            if len(data) > 2 * 1024 * 1024:
                return _response(502)
            return _response(status, data, {k: v for k, v in result.items() if k.lower() in
                  {"content-type", "mcp-protocol-version", "mcp-session-id", "retry-after", "allow"}})
        except Exception:
            # No raw requests, credentials or business data in logs.
            return _response(503)
        finally:
            _BUSY.release()
