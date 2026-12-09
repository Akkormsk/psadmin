"""Portable synchronous transport for a managed agent, separate from M3's model loop.

No network call on import, no tools, no mutations, no retries. Agent prose is
unverified; a business result must be established by the existing executor.
"""
from dataclasses import dataclass
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ExternalAgentError(Exception):
    """External turn failed or is incomplete; never retry mutations implicitly."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class ExternalAgentReply:
    text: str
    response_id: str | None
    usage: dict | None
    model: str | None


def call_external_agent(*, endpoint, api_key, messages, timeout, model=None,
                        max_response_bytes=1024 * 1024):
    """Send plain-text chat context to a trusted, configured agent endpoint.

    This baseline is intentionally synchronous and provider-neutral. Never
    pass the M3 function definitions: managed Timeweb MCP would be disabled.
    """
    url = urlsplit(endpoint)
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or not url.path.rstrip("/").endswith("/chat/completions")
            or not (url.scheme == "https" or
                    (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ExternalAgentError("Invalid external agent endpoint")
    if not isinstance(api_key, str) or not api_key.strip() or "\r" in api_key or "\n" in api_key:
        raise ExternalAgentError("External agent key is not configured")
    if not isinstance(timeout, (int, float)) or not 0 < timeout < float("inf"):
        raise ExternalAgentError("Invalid external agent timeout")
    if type(max_response_bytes) is not int or max_response_bytes <= 0:
        raise ExternalAgentError("Invalid external agent response limit")
    if not isinstance(messages, list) or not messages or any(
        not isinstance(m, dict) or set(m) != {"role", "content"}
        or m["role"] not in {"system", "user", "assistant"}
        or not isinstance(m["content"], str) for m in messages
    ):
        raise ExternalAgentError("Only plain-text system/user/assistant messages are supported")
    body = {"messages": messages, "stream": False}
    if model is not None:
        body["model"] = model
    request = Request(endpoint, data=json.dumps(body).encode("utf-8"), method="POST",
                      headers={"Authorization": "Bearer " + api_key,
                               "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(max_response_bytes + 1)
        if len(raw) > max_response_bytes:
            raise ExternalAgentError("External agent response exceeded limit")
        data = json.loads(raw)
        choice = data["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") != "stop" or message.get("tool_calls"):
            raise ExternalAgentError("External agent turn is incomplete")
        answer = message["content"]
        if not isinstance(answer, str) or not answer.strip():
            raise ExternalAgentError("External agent returned no text")
        usage = data.get("usage")
        return ExternalAgentReply(answer, data.get("id"), usage if isinstance(usage, dict) else None,
                                  data.get("model"))
    except HTTPError as exc:
        raise ExternalAgentError(f"External agent HTTP {exc.code}") from None
    except (URLError, OSError):
        raise ExternalAgentError("External agent connection failed; outcome unknown") from None
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise ExternalAgentError("Invalid external agent response") from None
