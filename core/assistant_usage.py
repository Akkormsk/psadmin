"""Owner-scoped usage and diagnostics; no model calls or business mutations."""
import json
from datetime import datetime, time, timedelta
from django.core.paginator import Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.utils import timezone
from tenders.chat_conversations import serialize_conversation, serialize_messages, serialize_debug_journal
from tenders.chat_usage import dialogue_usage
from tenders.models import OwnerInteraction, OwnerFeedbackEvent


def usage_context(request, grant):
    period = request.GET.get("period", "month")
    if period not in {"day", "week", "month"}:
        period = "month"
    now = timezone.now()
    today = timezone.localdate(now)
    day = today if period == "day" else today - timedelta(days=6) if period == "week" else today.replace(day=1)
    start = timezone.make_aware(datetime.combine(day, time.min))
    conversations = OwnerInteraction.objects.filter(
        engine_key=f"external:{grant.pk}", context__kind="assistant_conversation",
        context__owner_id=request.user.pk, context__integration_id=grant.pk,
    )
    events = OwnerFeedbackEvent.objects.filter(interaction__in=conversations, scope="assistant_conversation",
        created_at__gte=start, created_at__lte=now)
    receipts = events.filter(payload__data__external_usage__isnull=False)
    # Only recorded successful response receipts, not all internal provider requests.
    count = 0
    sums = {field: 0 for field in ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "duration_ms")}
    unknown = set()
    for payload in receipts.values_list("payload", flat=True).iterator(chunk_size=500):
        metrics = payload.get("data", {}).get("external_usage")
        if not isinstance(metrics, dict):
            continue
        count += 1
        for field in sums:
            value = metrics.get(field)
            if type(value) is not int or value < 0:
                unknown.add(field)
            else:
                sums[field] += value
    totals = {field: None if field in unknown or not count else value for field, value in sums.items()}
    totals["turns"] = count
    totals["requests"] = events.filter(payload__role="user").count()
    totals["average_seconds"] = round(totals["duration_ms"] / count / 1000, 1) if count and totals["duration_ms"] is not None else None
    listing = conversations.filter(Q(created_at__gte=start) | Q(pk__in=events.values("interaction_id"))).order_by("-created_at", "-pk")
    page = Paginator(listing, 25).get_page(request.GET.get("page"))
    rows = [{**serialize_conversation(item), "archived": item.status == "archived"} for item in page]
    calls = grant.calls.filter(created_at__gte=now - timedelta(days=1)).order_by("-pk")[:100]
    selected = request.GET.get("conversation", "")
    if selected and (not selected.isdecimal() or len(selected) > 18):
        raise Http404
    conversation = conversations.filter(pk=selected).first() if selected else None
    if selected and not conversation:
        raise Http404
    export = None
    if conversation or request.GET.get("format") == "mcp":
        selected_calls = grant.calls.filter(created_at__gte=now - timedelta(days=1), conversation_id=conversation.pk).order_by("-pk")[:100] if conversation else calls
        mcp = {"scope": "conversation" if conversation else "integration", "integration_id": grant.pk,
               "conversation_id": conversation.pk if conversation else None,
               "retention": "last 24 hours, up to 100 saved calls per integration; long records may be truncated",
               "correlation": "only verified turn references; old or untagged calls are omitted from conversation export",
               "calls": [{"id": c.pk, "created_at": c.created_at.isoformat(), "tool": c.tool,
                          "duration_ms": c.duration_ms, "status": c.status, "conversation_id": c.conversation_id,
                          "arguments": c.arguments, "result": c.result} for c in selected_calls]}
        export = {"exported_at": now.isoformat(), "mcp_journal": mcp}
        if conversation:
            messages = serialize_messages(conversation)
            export.update(conversation=serialize_conversation(conversation), messages=messages,
                          usage=dialogue_usage(messages), debug_journal=serialize_debug_journal(conversation))
    return {"usage_period": period, "usage_totals": totals, "usage_page": page, "usage_rows": rows,
            "usage_selected": conversation, "usage_export": json.dumps(export, ensure_ascii=False, indent=2, cls=DjangoJSONEncoder) if export is not None else "",
            "usage_calls": calls}


def export_response(context):
    if not context["usage_export"]:
        raise Http404
    response = HttpResponse(context["usage_export"], content_type="application/json; charset=utf-8")
    response["Content-Disposition"] = "attachment; filename=psadmin-diagnostics.json"
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response
