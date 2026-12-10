"""Bounded, grant-level TEST READ diagnostics, never an agent executor."""
import json
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.utils import timezone
from .models import ExternalMCPCall, ExternalMCPGrant

MAX_TEXT = 12000
MAX_CALLS = 100


def _bounded(value):
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + " … [обрезано]"


def record_call(digest, body, status, data, duration_ms, *, conversation_id=None):
    try:
        request = json.loads(body)
        if not isinstance(request, dict) or request.get("method") != "tools/call":
            return
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError):
            result = {"transport_status": status, "response_bytes": len(data)}
        arguments = params.get("arguments", {})
        if isinstance(arguments, dict) and "psadmin_turn_ref" in arguments:
            arguments = {**arguments, "psadmin_turn_ref": "[redacted]"}
        with transaction.atomic():
            grant = ExternalMCPGrant.objects.select_for_update().filter(digest=digest).first()
            if grant is None:
                return  # Old environment-only grants have no managed journal.
            ExternalMCPCall.objects.create(
                grant=grant, conversation_id=conversation_id, tool=params["name"][:120],
                arguments=_bounded(arguments), result=_bounded(result),
                status=status, duration_ms=max(0, duration_ms),
            )
            grant.calls.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()
            excess = list(grant.calls.order_by("-pk").values_list("pk", flat=True)[MAX_CALLS:])
            grant.calls.filter(pk__in=excess).delete()
    except (ValueError, UnicodeError, TypeError, DatabaseError, RecursionError):
        # Diagnostic storage failure must not change READ transport semantics.
        return
