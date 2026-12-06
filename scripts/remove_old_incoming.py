"""Remove only legacy untouched source cards after a private database backup."""
import json
from datetime import datetime, timezone

from django.db import transaction
from tender_selection.models import Tender, TenderDocument, TenderHistory


cutoff = datetime.fromisoformat("2026-12-06T06:37:07+00:00").astimezone(timezone.utc)
with transaction.atomic():
    old = Tender.objects.select_for_update().filter(
        status=Tender.NEW, review=Tender.UNREVIEWED,
        source__in=(Tender.EIS, Tender.EAT), created_at__lt=cutoff,
    )
    ids = list(old.values_list("pk", flat=True))
    related = {}
    for link in Tender._meta.related_objects:
        model = link.related_model
        if model in (TenderHistory, TenderDocument):
            continue
        count = model.objects.filter(**{link.field.name + "__in": ids}).count()
        if count:
            related[model._meta.label_lower] = count
    if related:
        raise RuntimeError("Legacy cards acquired protected related data: " + json.dumps(related))
    documents, _ = TenderDocument.objects.filter(tender_id__in=ids).delete()
    deleted, _ = old.delete()
    print(json.dumps({"old_incoming_removed": len(ids), "document_links_removed": documents,
                      "deleted_tender_and_history_related_rows": deleted}), flush=True)
