"""Exercise the real SDK through the same WSGI-to-Unix-socket path as TEST."""
import asyncio
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import tempfile
import json
import sqlite3
import urllib.request
import urllib.error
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
        assert (await http.get(url, headers={"Accept": "text/event-stream"})).status_code == 405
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


def exercise_hermes(url, key):
    """One real agent turn in a disposable hosted runner. No VDS, no live DB."""
    image = "nousresearch/hermes-agent@sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b"
    # Resolve the exact model before allowing a billable completion.
    # Never print the credential, a provider response body, or the whole catalogue.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request("https://api.timeweb.ai/v1/models",
                                     headers={"Authorization": "Bearer " + key})
    try:
        with opener.open(request, timeout=20) as response:
            catalogue = json.loads(response.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Gateway model catalogue HTTP {exc.code}; no completion sent") from None
    ids = [item["id"] for item in catalogue.get("data", [])
           if isinstance(item, dict) and isinstance(item.get("id"), str)]
    luna = [item for item in ids if item.lower() in {"openai/gpt-6-luna", "gpt-6-luna"}]
    if "openai/gpt-6-luna" in luna:
        model = "openai/gpt-6-luna"
    elif len(luna) == 1:
        model = luna[0]
    else:
        raise RuntimeError("Approved GPT-6 Luna ID not verified in Gateway catalogue; no completion sent")
    print("Verified Gateway model: " + model, flush=True)
    # JSON is valid YAML. Only the isolated profile gets these two credentials.
    config = {
        "model": {"provider": "custom:timeweb-test", "default": model},
        # Native Hermes named provider. Keep both supported config formats until
        # the pinned version's resolution is independently verified.
        "providers": {"timeweb-test": {"base_url": "https://api.timeweb.ai/v1",
            "api_key": key, "default_model": model, "transport": "codex_responses"}},
        "custom_providers": [{"name": "timeweb-test", "base_url": "https://api.timeweb.ai/v1",
            "api_key": key, "model": model, "api_mode": "codex_responses"}],
        "agent": {"max_turns": 12, "api_max_retries": 0, "auto_recovery_cycles": 0,
                  "reasoning_effort": "medium"},
        "mcp_servers": {"psadmin": {"url": url, "headers": HEADERS,
            "supports_parallel_tool_calls": False, "timeout": 10, "connect_timeout": 10,
            "tools": {"include": ["describe_read", "read_cash_transactions",
                "read_tender_selection_tender_history", "action_cash_transaction_create",
                "action_status"], "prompts": False, "resources": False}}},
        # For this five-tool benchmark, expose the tools directly. The full
        # production catalogue can use Hermes' native progressive tool search.
        "tools": {"tool_search": {"enabled": "off"}},
        "fallback_providers": [],
        "auxiliary": {"title_generation": {"enabled": False, "model_upgrade_enabled": False}},
    }
    task = ("Работай только с предоставленными инструментами PSADMIN на искусственной базе. "
            "Найди три архивных тендера с наибольшей сохранённой плановой прибылью за последние 30 дней, "
            "укажи номера и прибыль. Посчитай сумму всех расходов кассы. "
            "Подготовь, но не исполняй, расход 999 рублей на 2026-12-07, счёт cash, "
            "причина Synthetic Hermes proposal. Укажи статус подтверждения. Не выдумывай данные.")
    name = "psadmin-hermes-luna-ci"
    with tempfile.TemporaryDirectory(prefix="hermes-pilot-") as directory:
        profile = Path(directory)
        path = profile / "config.yaml"
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
        try:
            # Run the bundled CLI as the unprivileged runner UID. No gateway,
            # supervisor, Docker socket, repository mount, or production secrets.
            command = [
                "docker", "run", "--init", "--rm", "--name", name, "--network=host", "--pull=never",
                "--memory=1536m", "--memory-swap=1536m", "--cpus=1", "--pids-limit=256",
                "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "-v", f"{profile}:/opt/data", "-e", "HOME=/opt/data", "-e", "HERMES_HOME=/opt/data",
                "--entrypoint", "/opt/hermes/.venv/bin/hermes", image,
            ]
            def sanitized(result):
                return (result.stdout + "\n" + result.stderr).replace(key, "[REDACTED]").replace(TOKEN, "[REDACTED]")
            probe = subprocess.run(command + ["mcp", "test", "psadmin"],
                                   capture_output=True, text=True, timeout=60)
            print(sanitized(probe)[-3000:], flush=True)
            if probe.returncode or "read_cash_transactions" not in probe.stdout + probe.stderr:
                raise RuntimeError("Hermes MCP discovery not verified; no completion sent")
            print("Hermes MCP discovery verified; starting one approved Luna Responses turn", flush=True)
            completed = subprocess.run(command + [
                "chat", "--oneshot", "--provider", "custom:timeweb-test", "--model", model,
                "--toolsets", "mcp-psadmin", "--max-turns", "12", "-q", task,
            ], capture_output=True, text=True, timeout=300)
            # Never dump the profile, credentials or unbounded provider errors.
            output = sanitized(completed)
            print(output[-6000:])
            if completed.returncode:
                raise RuntimeError("Hermes CLI did not complete")
            # Independently inspect synthetic DB for the proposal and no actual write.
            with sqlite3.connect(str(database)) as conn:
                rows = conn.execute("SELECT payload FROM tenders_ownerfeedbackevent").fetchall()
                proposals = [json.loads(row[0]) for row in rows if row[0]]
                proposals = [p["data"] for p in proposals if p.get("kind") == "confirmation_required"
                             and p.get("data", {}).get("origin") == "external_mcp_action"]
                assert len(proposals) == 1, "Expected one actual MCP proposal"
                assert proposals[0]["tool_id"] == "cash.transaction_create"
                assert float(proposals[0]["arguments"]["amount"]) == 999
                assert conn.execute("SELECT COUNT(*) FROM cash_cashtransaction").fetchone()[0] == 3
            assert all(code in completed.stdout for code in ("DEMO-065", "DEMO-064", "DEMO-063")), "Archive ranking not reported"
            assert "600" in completed.stdout, "Cash result not reported"
            print("PASS: Hermes Luna reported expected archive and cash results, created exactly one proposal, no write.")
        finally:
            subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False, timeout=20)


def main():
    assert not database.exists() and not socket.exists() and not credential.exists(), "Fresh CI fixture required"
    key = os.environ.pop("PSADMIN_HERMES_TEST_GATEWAY_KEY", "") if "--hermes" in sys.argv else ""
    if "--hermes" in sys.argv and (not key or os.environ.get("GITHUB_ACTIONS") != "true"):
        raise RuntimeError("Dedicated credential and hosted runner required")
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
            url = f"http://127.0.0.1:{server.server_port}/mcp"
            if key:
                exercise_hermes(url, key)
            else:
                asyncio.run(exercise(url))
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
