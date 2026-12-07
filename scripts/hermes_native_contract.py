"""Test the PINNED Hermes runtime using a local fake provider only.

Run inside the official image with --network=none. No actual AI provider,
PSADMIN database, credentials, or server deployment is involved.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import threading
import tempfile
import socket
import http.client
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

spec = importlib.util.spec_from_file_location("native_transport", "/fixture/hermes_transport.py")
import sys
transport = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = transport
spec.loader.exec_module(transport)

calls = []
MARKER = "PSADMIN_NATIVE_HISTORY_8ec1"
API = "http://127.0.0.1:8642"
KEY = "fixture-api-only-no-external-provider"
MODEL = "gpt-4.1-mini"
MCP_MODE = "--mcp" in sys.argv
MCP_TOKEN = os.environ.get("FIXTURE_MCP_TOKEN", "")
TOOL_CALLS = []


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(15)
        self.sock.connect("/mcp-socket/mcp.sock")


class MCPRelay(BaseHTTPRequestHandler):
    """Test-only HTTP relay to existing fixture Unix socket; no MCP logic."""
    def log_message(self, *_):
        pass

    def forward(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        assert 0 <= length <= 32768
        body = self.rfile.read(length)
        conn = UnixConnection("test.admin.psodin.ru", timeout=15)
        try:
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in {"host", "connection", "content-length",
                                           "transfer-encoding"}}
            headers["Host"] = "test.admin.psodin.ru"
            conn.request(self.command, "/mcp", body=body, headers=headers)
            reply = conn.getresponse()
            payload = reply.read(1024 * 1024 + 1)
            assert len(payload) <= 1024 * 1024
            self.send_response(reply.status)
            for k, v in reply.getheaders():
                if k.lower() not in {"connection", "content-length", "transfer-encoding",
                                     "server", "date"}:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            conn.close()

    do_GET = do_POST = do_DELETE = forward


def fixture_tool_message(body):
    """Scripted provider drives the real agent loop, never executes a tool."""
    messages = body.get("messages", [])
    names = [t.get("function", {}).get("name", "") for t in body.get("tools", [])]
    user = [m.get("content") for m in messages if m.get("role") == "user"]
    latest_user = max(i for i, m in enumerate(messages) if m.get("role") == "user")
    results = [m for m in messages[latest_user+1:] if m.get("role") == "tool"]
    assert not any(n.endswith("action_cash_transaction_delete") or n.endswith("confirm_action")
                   for n in names), names
    def call(suffix, args):
        matches = [name for name in names if name.endswith(suffix)]
        assert len(matches) == 1, (suffix, names)
        TOOL_CALLS.append(suffix)
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_fixture_" + str(len(TOOL_CALLS)), "type": "function",
            "function": {"name": matches[0], "arguments": json.dumps(args)}}]}, "tool_calls"
    def evidence(index, marker):
        content = str(results[index].get("content", ""))
        assert marker in content, (marker, content[:1000])
        return content
    if "native-confirmed" in str(user[-1]):
        if not results:
            request_id = int(str(user[-1]).split("native-confirmed:")[-1].strip())
            return call("action_status", {"request_id": request_id})
        if len(results) == 1:
            evidence(0, "completed")
            return call("read_cash_transactions", {"plan": {"fields": ["amount"],
                "aggregates": [{"op": "sum", "field": "amount"}]}})
        evidence(1, "1599")
        return {"role": "assistant", "content": "fixture-confirmed-1599"}, "stop"
    if "native-business" in str(user[-1]):
        if not results:
            return call("read_tender_selection_tender_history", {"plan": {
                "fields": ["purchase_number", "planned_profit"], "order_by": "-planned_profit", "limit": 3}})
        if len(results) == 1:
            content = evidence(0, "DEMO-065")
            assert "DEMO-064" in content and "DEMO-063" in content
            return call("read_cash_transactions", {"plan": {"fields": ["amount"],
                "aggregates": [{"op": "sum", "field": "amount"}]}})
        if len(results) == 2:
            evidence(1, "600")
            return call("action_cash_transaction_create", {"operation_date": "2026-12-07",
                "account": "cash", "direction": "expense", "amount": 999,
                "reason": "Synthetic native contract"})
        evidence(2, "waiting_confirmation")
        return {"role": "assistant", "content": "fixture-proposal-600"}, "stop"
    raise AssertionError("Unexpected fixture provider user input")


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, data, status=200):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply({"object": "list", "data": [{"id": MODEL, "object": "model",
                    "created": 1, "owned_by": "fixture"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.path.endswith("/chat/completions"):
            self.reply({"error": {"message": "fixture supports chat completions only"}}, 400)
            return
        messages = body.get("messages", [])
        user = [m.get("content") for m in messages if m.get("role") == "user"]
        calls.append(json.loads(json.dumps(user)))
        # Return evidence of the actual history received by Hermes' provider,
        # rather than simulating recall in the PSADMIN client.
        if user and "native-second" in str(user[-1]):
            answer = "history-present" if MARKER in str(user[:-1]) else "history-missing"
        else:
            answer = "fixture-first"
        message = {"role": "assistant", "content": answer}
        finish = "stop"
        if MCP_MODE:
            message, finish = fixture_tool_message(body)
        if body.get("stream"):
            chunks = [{"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                "model": MODEL, "choices": [{"index": 0, "delta": {**message, **({"tool_calls": [{**message["tool_calls"][0], "index": 0}]} if "tool_calls" in message else {})},
                "finish_reason": None}]}, {"id": "fixture", "object": "chat.completion.chunk",
                "created": 1, "model": MODEL, "choices": [{"index": 0, "delta": {},
                "finish_reason": finish}], "usage": {"prompt_tokens": 10,
                "completion_tokens": 2, "total_tokens": 12}}]
            raw = ("".join("data: " + json.dumps(item) + "\n\n" for item in chunks)
                   + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        else:
            self.reply({"id": "fixture", "object": "chat.completion", "created": 1,
                "model": MODEL, "choices": [{"index": 0, "message": message,
                "finish_reason": finish}], "usage": {"prompt_tokens": 10,
                "completion_tokens": 2, "total_tokens": 12}})


def get(path, key=KEY):
    with urlopen(Request(API + path, headers={"Authorization": "Bearer " + key}), timeout=5) as response:
        return json.load(response)


def main():
    assert os.geteuid() != 0, "The pinned gateway must run without root privileges"
    print("Native probe UID:", os.geteuid(), flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", 18081), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = Path(tempfile.mkdtemp(prefix="hermes-native-"))
    if MCP_MODE:
        assert len(MCP_TOKEN) >= 43
        relay = ThreadingHTTPServer(("127.0.0.1", 18082), MCPRelay)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:18081/v1"
    config = {
        "model": {"provider": "custom:fixture", "default": MODEL},
        "providers": {"fixture": {"base_url": base, "api_key": "fixture-only",
            "default_model": MODEL, "transport": "chat_completions"}},
        "custom_providers": [{"name": "fixture", "base_url": base, "api_key": "fixture-only",
            "model": MODEL, "api_mode": "chat_completions"}],
        "agent": {"max_turns": 3, "api_max_retries": 0, "auto_recovery_cycles": 0},
        "platform_toolsets": {"api_server": ["memory", "skills"]},
        "fallback_providers": [],
        "auxiliary": {"title_generation": {"enabled": False, "model_upgrade_enabled": False}},
        "gateway": {"api_server": {"max_concurrent_runs": 1}},
    }
    if MCP_MODE:
        config["agent"]["max_turns"] = 8
        config["mcp_servers"] = {"psadmin": {"url": "http://127.0.0.1:18082/mcp",
            "headers": {"Authorization": "Bearer " + MCP_TOKEN},
            "supports_parallel_tool_calls": False, "timeout": 10, "connect_timeout": 10,
            "tools": {"prompts": False, "resources": False}}}
        config["platform_toolsets"]["api_server"] = ["mcp-psadmin"]
        config["tools"] = {"tool_search": {"enabled": "off"}}
    (home / "config.yaml").write_text(json.dumps(config))
    env = {**os.environ, "HOME": str(home), "HERMES_HOME": str(home),
           "API_SERVER_ENABLED": "true", "API_SERVER_HOST": "127.0.0.1",
           "API_SERVER_KEY": KEY, "HERMES_GATEWAY_NO_SUPERVISE": "1",
           "OPENAI_API_KEY": "fixture-only", "OPENAI_BASE_URL": base}
    log = home / "native-contract.log"
    def start():
        with log.open("a") as output:
            proc = subprocess.Popen(["/opt/hermes/.venv/bin/hermes", "gateway", "run"],
                                    env=env, stdout=output, stderr=subprocess.STDOUT)
        for _ in range(90):
            if proc.poll() is not None:
                break
            try:
                if get("/health").get("status") == "ok":
                    return proc
            except OSError:
                pass
            time.sleep(1)
        stop(proc)
        print(log.read_text(errors="replace")[-10000:].replace(KEY, "[fixture-key]").replace(MCP_TOKEN or KEY, "[fixture-mcp-token]"), flush=True)
        raise RuntimeError("Pinned gateway failed to start")
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    proc = start()
    try:
        from urllib.error import HTTPError
        try:
            get("/v1/models", key="wrong")
        except HTTPError as error:
            assert error.code in (401, 403), error.code
        else:
            raise AssertionError("Hermes accepted invalid API key")
        models = get("/v1/models")
        assert models["data"], "No agent model advertised"
        model = models["data"][0]["id"]
        args = {"endpoint": API + "/v1/responses", "api_key": KEY, "model": model,
                "timeout": 60}
        if MCP_MODE:
            endpoint = "http://127.0.0.1:18082/mcp"
            headers = {"Authorization": "Bearer " + MCP_TOKEN,
                       "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
            # Server-side denial independent of any agent tool filtering.
            data = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "action_cash_transaction_delete", "arguments": {"transaction_id": 1}}}
            with urlopen(Request(endpoint, data=json.dumps(data).encode(), headers=headers), timeout=15) as denied:
                result = json.load(denied)
                assert "error" in result or result.get("result", {}).get("isError"), result
            first = transport.send_turn(**args, text="native-business", request_id="fixture-business")
            assert first.text == "fixture-proposal-600", first.text[:200]
            exchange = Path("/fixture-exchange")
            (exchange / "proposal-ready").write_text("ready")
            for _ in range(90):
                marker = exchange / "confirmed-id"
                if marker.is_file():
                    request_id = int(marker.read_text())
                    break
                time.sleep(1)
            else:
                raise AssertionError("Host UI confirmation timed out")
            second = transport.send_turn(**args, text="native-confirmed:" + str(request_id),
                previous_response_id=first.response_id, request_id="fixture-followup")
            assert second.text == "fixture-confirmed-1599", second.text[:200]
            assert TOOL_CALLS == ["read_tender_selection_tender_history", "read_cash_transactions",
                "action_cash_transaction_create", "action_status", "read_cash_transactions"], TOOL_CALLS
            print(json.dumps({"local_provider_requests": len(calls), "mcp_tool_calls": len(TOOL_CALLS),
                              "user_turns": 2}), flush=True)
            print("PASS: native Hermes Gateway, MCP read/rank, proposal, independent UI confirmation, reread and denied tool", flush=True)
            return
        first = transport.send_turn(**args, text=MARKER, request_id="fixture-first")
        assert first.text == "fixture-first", first.text[:120]
        # A second conversation must not inherit the first.
        independent = transport.send_turn(**args, text="native-second", request_id="fixture-independent")
        assert independent.text == "history-missing", independent.text[:120]
        second = transport.send_turn(**args, text="native-second", request_id="fixture-second",
                                     previous_response_id=first.response_id)
        assert second.text == "history-present", second.text[:120]
        print("PASS: pinned native Responses continuity and independent session; no history replay by client", flush=True)
        stop(proc)
        proc = start()
        third = transport.send_turn(**args, text="native-second", request_id="fixture-restart",
                                    previous_response_id=second.response_id)
        assert third.text == "history-present", third.text[:120]
        print("PASS: native response chain survived gateway restart", flush=True)
        # Count real loopback provider requests; auxiliary completions are not
        # silently assumed absent. This is not a paid model benchmark.
        print(json.dumps({"local_provider_requests": len(calls), "user_turns": 4}), flush=True)
        for route in ("/v1/capabilities", "/v1/skills", "/v1/toolsets"):
            try:
                get(route)
                print("Native capability available: " + route, flush=True)
            except HTTPError as exc:
                print("Native capability unavailable: " + route + " HTTP " + str(exc.code), flush=True)
    finally:
        stop(proc)
        server.shutdown()
        # Synthetic only; bounded output for diagnosing pinned incompatibility.
        print(log.read_text(errors="replace")[-8000:].replace(KEY, "[fixture-key]").replace(MCP_TOKEN or KEY, "[fixture-mcp-token]"))


if __name__ == "__main__":
    main()
