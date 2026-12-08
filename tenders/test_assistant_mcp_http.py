from datetime import date
import hashlib
import os
import ssl
from importlib.util import find_spec
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
from unittest import skipUnless

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase

from cash.models import CashTransaction
from .assistant_mcp import MCPReadBridge, ReadScope
from .assistant_mcp_http import build_mcp_http_app


@skipUnless(find_spec("mcp"), "Optional MCP SDK installed in dedicated CI")
class MCPHTTPTests(TransactionTestCase):
    def setUp(self):
        import uvicorn
        self.owner = get_user_model().objects.create_superuser(
            "http-fixture", "http@example.test", "fixture-password")
        rows = [CashTransaction.objects.create(
            operation_date=date(2026, 12, 7), account="cash", direction="expense",
            amount=str(amount), reason="synthetic", created_by=self.owner,
        ) for amount in (10, 20, 100)]
        self.ids = [row.pk for row in rows]
        self.token = secrets.token_urlsafe(32)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "credential.sha256"
        self.rotate(self.token)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.addCleanup(sock.close)
        self.host = f"127.0.0.1:{sock.getsockname()[1]}"
        cert = os.environ.get("MCP_TEST_TLS_CERT")
        key = os.environ.get("MCP_TEST_TLS_KEY")
        self.assertEqual(bool(cert), bool(key))
        self.verify = ssl.create_default_context(cafile=cert) if cert else True
        self.url = f"{'https' if cert else 'http'}://{self.host}/mcp"
        bridge = MCPReadBridge(actor_id=self.owner.pk, scopes={
            "cash.transactions": ReadScope(tuple(self.ids[:2]), ("amount", "direction"))
        })
        app = build_mcp_http_app(bridge, credential_file=self.file,
                                 allowed_hosts=[self.host], max_request_bytes=8192)
        self.server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning",
                                                    lifespan="on", timeout_graceful_shutdown=3,
                                                    ssl_certfile=cert, ssl_keyfile=key))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        until = time.monotonic() + 10
        while not self.server.started and self.thread.is_alive() and time.monotonic() < until:
            time.sleep(.02)
        self.assertTrue(self.server.started, "MCP HTTP server did not start")

    def stop_server(self):
        self.server.should_exit = True
        self.thread.join(6)
        self.assertFalse(self.thread.is_alive(), "MCP HTTP server did not stop")

    def rotate(self, token):
        self.file.write_text(hashlib.sha256(token.encode()).hexdigest(), encoding="ascii")
        self.file.chmod(0o600)

    def post(self, *, token=None, extra_headers=None, content=None):
        import httpx2
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        headers.update(extra_headers or {})
        if content is None:
            content = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}}'
        return httpx2.post(self.url, headers=headers, content=content, timeout=5, trust_env=False, verify=self.verify)

    def test_http_denies_missing_wrong_revoked_credential_host_origin_and_oversize(self):
        self.assertEqual(self.post().status_code, 401)
        self.assertEqual(self.post(token="x" * 43).status_code, 401)
        self.assertEqual(self.post(token=self.token, extra_headers={"Host": "untrusted.example"}).status_code, 421)
        self.assertEqual(self.post(token=self.token, extra_headers={"Origin": "https://untrusted.example"}).status_code, 403)
        self.assertEqual(self.post(token=self.token, content=b"x" * 8193).status_code, 413)
        response = self.post(token=self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        new = secrets.token_urlsafe(32)
        self.rotate(new)
        self.assertEqual(self.post(token=self.token).status_code, 401)
        self.assertEqual(self.post(token=new).status_code, 200)
        self.file.unlink()
        self.assertEqual(self.post(token=new).status_code, 401)
        self.assertEqual(CashTransaction.objects.count(), 3)

    def test_optional_get_stream_rejected_without_blocking_post(self):
        import httpx2
        response = httpx2.get(self.url, headers={"Accept": "text/event-stream",
            "Authorization": "Bearer " + self.token}, timeout=2, trust_env=False, verify=self.verify)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.post(token=self.token).status_code, 200)

    def test_tls_rejects_untrusted_certificate(self):
        if not self.url.startswith("https:"):
            self.skipTest("TLS certificate supplied by VDS pilot")
        import httpx2
        with self.assertRaises(httpx2.ConnectError):
            httpx2.get(self.url, timeout=5, trust_env=False)

    def test_revoked_owner_denied_even_with_valid_credential(self):
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        self.assertEqual(self.post(token=self.token).status_code, 403)

    def test_official_client_over_real_tcp_legacy_and_auto(self):
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        async def exercise():
            for mode in ("legacy", "auto"):
                async with httpx2.AsyncClient(
                    headers={"Authorization": "Bearer " + self.token},
                    timeout=5, trust_env=False, verify=self.verify,
                ) as http:
                    transport = streamable_http_client(self.url, http_client=http)
                    async with Client(transport, mode=mode, cache=None, read_timeout_seconds=5) as client:
                        tools = await client.list_tools()
                        self.assertEqual([tool.name for tool in tools.tools], ["read_cash_transactions"])
                        result = await client.call_tool("read_cash_transactions", {
                            "plan": {"fields": ["id", "amount"], "aggregates": [{"field": "amount", "op": "sum"}]}})
                        self.assertFalse(result.is_error)
                        self.assertEqual(result.structured_content["total_count"], 2)
                        self.assertEqual(float(result.structured_content["aggregates"]["sum_amount"]), 30)
                        expanded = await client.call_tool("read_cash_transactions", {"plan": {
                            "fields": ["id"], "filters": [{"field": "id", "op": "eq", "value": self.ids[2]}]}})
                        self.assertFalse(expanded.is_error)
                        self.assertEqual(expanded.structured_content["records"], [])
                        denied = await client.call_tool("read_cash_transactions", {"plan": {"fields": ["reason"]}})
                        self.assertTrue(denied.is_error)
                        denied = await client.call_tool("cash_transaction_create", {})
                        self.assertTrue(denied.is_error)

        async_to_sync(exercise)()
        self.assertEqual(CashTransaction.objects.count(), 3)
