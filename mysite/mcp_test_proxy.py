"""TEST-only MCP transport to the isolated fixture container, not a business API."""
import hashlib
import hmac
import http.client
import os
from pathlib import Path
import re
import socket
import threading

from django.http import HttpResponse

SOCKET_DIR = Path("/mcp-socket")
TEST_HOST = "test.admin.psodin.ru"
MAX_BODY = 32768
MAX_RESPONSE = 2 * 1024 * 1024
_BUSY = threading.BoundedSemaphore(1)
FORWARD = ("Accept", "Content-Type", "MCP-Protocol-Version", "Mcp-Session-Id", "Last-Event-ID")
RETURN = ("Content-Type", "WWW-Authenticate", "Retry-After", "MCP-Protocol-Version", "Mcp-Session-Id", "Allow")


class UnixHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(SOCKET_DIR / "mcp.sock"))


def _response(status, content=b"", headers=None):
    response = HttpResponse(content, status=status, headers=headers or {})
    response["Cache-Control"] = "no-store"
    return response


class MCPTestProxyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path != "/mcp":
            return self.get_response(request)
        if (os.environ.get("PSADMIN_MCP_TEST_PROXY") != "1"
                or request.get_host() != TEST_HOST or not request.is_secure()):
            return _response(404)
        if request.META.get("QUERY_STRING") or request.headers.get("Origin"):
            return _response(403)
        if request.method not in {"POST", "GET", "DELETE"}:
            return _response(405, headers={"Allow": "POST, GET, DELETE"})
        auth = request.headers.get("Authorization", "")
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43,128}", auth):
            return _response(401, headers={"WWW-Authenticate": "Bearer"})
        try:
            with (SOCKET_DIR / "credential.sha256").open("r", encoding="ascii") as file:
                digest = file.read(128).strip()
        except (OSError, UnicodeError):
            return _response(503)
        if not hmac.compare_digest(hashlib.sha256(auth[7:].encode("ascii")).hexdigest(), digest):
            return _response(401, headers={"WWW-Authenticate": "Bearer"})
        length = request.META.get("CONTENT_LENGTH", "")
        if request.method == "POST" and not length:
            return _response(411)
        if length and (not length.isascii() or not length.isdecimal() or len(length) > 8 or int(length) > MAX_BODY):
            return _response(413)
        if not _BUSY.acquire(blocking=False):
            return _response(429, headers={"Retry-After": "2"})
        conn = UnixHTTPConnection(TEST_HOST, timeout=10)
        try:
            body = request.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                return _response(413)
            headers = {key: request.headers[key] for key in FORWARD if key in request.headers}
            headers.update({"Host": TEST_HOST, "Authorization": auth, "Connection": "close"})
            conn.request(request.method, "/mcp", body=body, headers=headers)
            upstream = conn.getresponse()
            content = upstream.read(MAX_RESPONSE + 1)
            if len(content) > MAX_RESPONSE:
                return _response(502)
            response_headers = {key: upstream.getheader(key) for key in RETURN if upstream.getheader(key)}
            return _response(upstream.status, content, response_headers)
        except (OSError, http.client.HTTPException, ValueError):
            return _response(503)
        finally:
            conn.close()
            _BUSY.release()
