"""Exercise the real SDK through the same WSGI-to-Unix-socket path as TEST."""
import asyncio
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from wsgiref.simple_server import make_server

os.environ["DJANGO_SETTINGS_MODULE"] = "mysite.settings"
os.environ["DJANGO_ALLOWED_HOSTS"] = "test.admin.psodin.ru,localhost,127.0.0.1"
os.environ["PSADMIN_MCP_TEST_PROXY"] = "1"
os.environ["DB_ENGINE"] = "sqlite"
from django.core.wsgi import get_wsgi_application
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

TOKEN = secrets.token_urlsafe(32)
HEADERS = {"Host": "test.admin.psodin.ru", "X-Forwarded-Proto": "https",
           "Authorization": "Bearer " + TOKEN}
socket = Path("/mcp-socket/mcp.sock")
credential = socket.with_name("credential.sha256")
database = Path("/tmp/psadmin-mcp-fixture.sqlite3")


async def exercise(url):
    async with httpx2.AsyncClient(headers=HEADERS, timeout=10, trust_env=False) as http:
        assert (await http.get(url, headers={"Authorization": "Bearer " + "x"*43})).status_code == 401
        assert (await http.get(url, headers={"Host": "localhost"})).status_code == 404
        assert (await http.get(url, headers={"Origin": "https://other.example"})).status_code == 403
        assert (await http.post(url, content=b"x"*32769)).status_code == 413
        async with Client(streamable_http_client(url, http_client=http), mode="legacy",
                          cache=None, read_timeout_seconds=10) as client:
            tools = await client.list_tools()
            names = {tool.name for tool in tools.tools}
            assert {"describe_read", "read_cash_transactions", "read_tender_selection_tender_history",
                    "action_cash_transaction_create", "action_status"} <= names
            assert "confirm_action" not in names
            result = await client.call_tool("read_cash_transactions", {"plan": {
                "fields": ["amount"], "aggregates": [{"op": "sum", "field": "amount"}]}})
            assert not result.is_error, result.content
            assert float(result.structured_content["aggregates"]["sum_amount"]) == 600
            result = await client.call_tool("read_tender_selection_tender_history", {"plan": {
                "fields": ["purchase_number", "planned_profit"], "order_by": "-planned_profit", "limit": 3}})
            assert not result.is_error, result.content
            assert result.structured_content["total_count"] == 65
            assert result.structured_content["records"][0]["purchase_number"] == "DEMO-065"
            result = await client.call_tool("action_cash_transaction_create", {
                "operation_date": "2026-12-07", "account": "cash", "direction": "expense",
                "amount": 999, "reason": "Synthetic proposal"})
            assert not result.is_error, result.content
            assert result.structured_content["status"] == "waiting_confirmation"
            status = await client.call_tool("action_status", {"request_id": result.structured_content["request_id"]})
            assert status.structured_content["status"] == "waiting_confirmation"
            result = await client.call_tool("read_cash_transactions", {"plan": {"fields": ["amount"]}})
            assert result.structured_content["total_count"] == 3
        # Valid requests share a bounded bucket; they cannot enqueue arbitrary work.
        limited = False
        for _ in range(35):
            response = await http.post(url, json={"jsonrpc":"2.0","id":1,"method":"initialize",
                "params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"rate","version":"1"}}},
                headers={"Accept":"application/json, text/event-stream"})
            if response.status_code == 429:
                limited = True
                break
        assert limited, "Rate limit did not engage"
        credential.unlink()
        assert (await http.get(url)).status_code == 503
    print("PASS: official MCP SDK, synthetic archive, ACTION preview without execution, revoked credential")


def main():
    assert not database.exists() and not socket.exists() and not credential.exists(), "Fresh CI fixture required"
    env = os.environ.copy()
    env.update({"DJANGO_SETTINGS_MODULE": "mysite.mcp_pilot_settings",
                "PSADMIN_MCP_TEST_TOKEN_SHA256": hashlib.sha256(TOKEN.encode()).hexdigest()})
    pilot = subprocess.Popen([sys.executable, "manage.py", "run_mcp_pilot"], env=env)
    try:
        for _ in range(200):
            if socket.exists() and credential.exists():
                break
            if pilot.poll() is not None:
                raise RuntimeError("Fixture process exited")
            time.sleep(.1)
        else:
            raise RuntimeError("Fixture startup timeout")
        server = make_server("127.0.0.1", 0, get_wsgi_application())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(exercise(f"http://127.0.0.1:{server.server_port}/mcp"))
        finally:
            server.shutdown()
            server.server_close()
    finally:
        pilot.terminate()
        try:
            pilot.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pilot.kill()
            pilot.wait()
        database.unlink(missing_ok=True)
        socket.unlink(missing_ok=True)
        credential.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
