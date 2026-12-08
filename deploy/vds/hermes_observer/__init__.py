"""Observe Hermes lifecycle events without changing any request or result.

Numeric metrics and native identifiers only, written to Hermes' existing
rotating agent log. No model calls, external service, additional database,
prompt retention, policy decisions or optimization thresholds.
"""
import json
import logging
import math
import os
from pathlib import Path
import re

LOG = logging.getLogger("psadmin.hermes.observer")
IDENTITY = ("session_id", "turn_id", "task_id", "api_request_id", "tool_call_id",
            "provider", "model", "api_mode", "platform", "tool_name", "status",
            "finish_reason", "error_type", "task", "auxiliary_task")
NUMERIC = ("api_duration", "duration_ms", "api_call_count", "retry_count",
           "message_count", "tool_count", "approx_input_tokens", "request_char_count",
           "assistant_content_chars", "assistant_tool_call_count", "started_at", "ended_at")
TOKEN_KEYS = ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens",
              "completion_tokens", "cache_read_tokens", "cache_write_tokens",
              "cached_tokens", "reasoning_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens", "uncached_input_tokens")
TOKEN_DETAIL_KEYS = ("input_tokens_details", "output_tokens_details",
                     "prompt_tokens_details", "completion_tokens_details")


def _identifier(value):
    # Never log free-form exception messages, URLs, prompts or tool arguments.
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/@-]{1,200}", value) else None


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _usage(value):
    if not isinstance(value, dict):
        return None
    result = {key: value[key] for key in TOKEN_KEYS if _number(value.get(key)) is not None}
    for key in TOKEN_DETAIL_KEYS:
        details = value.get(key)
        if isinstance(details, dict):
            numeric = {k: details[k] for k in TOKEN_KEYS if _number(details.get(k)) is not None}
            if numeric:
                result[key] = numeric
    return result or None


def _json_bytes(value):
    # Sizes of Hermes' sanitized snapshot, not exact billed category tokens.
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (ValueError, TypeError):
        return None


def _emit(event, payload):
    record = {"event": event}
    for key in IDENTITY:
        value = _identifier(payload.get(key))
        if value is not None:
            record[key] = value
    for key in NUMERIC:
        value = _number(payload.get(key))
        if value is not None:
            record[key] = value
    usage = _usage(payload.get("usage"))
    if usage is not None:
        record["usage"] = usage
    if event == "pre_api_request":
        # The pinned native hook exposes system_prompt and request_messages
        # separately from the redacted request summary. Measure their byte
        # lengths in memory only, without logging text or creating a copy of history.
        system = payload.get("system_prompt")
        if isinstance(system, str):
            record["system_prompt_bytes"] = len(system.encode("utf-8"))
        messages = payload.get("request_messages")
        if isinstance(messages, list):
            sizes_by_role = {}
            for message in messages:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role not in ("system", "developer", "user", "assistant", "tool"):
                    role = "other"
                size = _json_bytes(message)
                if size is not None:
                    sizes_by_role[role] = sizes_by_role.get(role, 0) + size
            record["request_message_bytes_by_role"] = sizes_by_role
        # Read numeric sizes only from the documented sanitized request view.
        request = payload.get("request")
        if isinstance(request, dict):
            sizes = {}
            for key in ("instructions", "system", "tools", "messages", "input"):
                if key in request:
                    size = _json_bytes(request[key])
                    if size is not None:
                        sizes[key] = size
            if sizes:
                record["sanitized_request_bytes_by_field"] = sizes
    if event == "post_tool_call":
        result = payload.get("result")
        if isinstance(result, str):
            record["result_bytes"] = len(result.encode("utf-8"))
    LOG.info("PSADMIN_OBSERVATION %s", json.dumps(record, separators=(",", ":")))


def _observer(event):
    def receive(**kwargs):
        try:
            _emit(event, kwargs)
        except Exception:
            # Observability must never block, modify or retry business work.
            LOG.warning("PSADMIN_OBSERVATION_FAILED event=%s", event)
        return None
    return receive


def register(ctx):
    for event in ("pre_api_request", "post_api_request", "api_request_error",
                  "post_auxiliary_call", "post_tool_call", "post_compaction"):
        ctx.register_hook(event, _observer(event))
    # Marker is not evidence of provider usage; only hook registration.
    boot = os.environ.get("PSADMIN_OBSERVER_BOOT")
    if boot:
        folder = Path(os.environ["HERMES_HOME"]) / "plugin-data" / "psadmin-observer"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = folder / "ready"
        marker.write_text(boot, encoding="utf-8")
        marker.chmod(0o600)
    LOG.info("PSADMIN_OBSERVER_REGISTERED")
