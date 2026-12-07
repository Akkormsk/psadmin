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
        if body.get("stream"):
            chunks = [{"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                "model": MODEL, "choices": [{"index": 0, "delta": message,
                "finish_reason": None}]}, {"id": "fixture", "object": "chat.completion.chunk",
                "created": 1, "model": MODEL, "choices": [{"index": 0, "delta": {},
                "finish_reason": "stop"}], "usage": {"prompt_tokens": 10,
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
                "finish_reason": "stop"}], "usage": {"prompt_tokens": 10,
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
        print(log.read_text(errors="replace")[-10000:].replace(KEY, "[fixture-key]"), flush=True)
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
        print(log.read_text(errors="replace")[-8000:].replace(KEY, "[fixture-key]"))


if __name__ == "__main__":
    main()
