"""Read-only counts for old incoming cards and the TEST search index."""
import hashlib
import json
from datetime import datetime, timezone

from django.db.models import Count
from tender_selection.models import EisCollectionCell, EisIntakeSettings, Tender, TenderHistory


# PROD opened the TEST release after this instant. Earlier unreviewed source
# cards belong to the legacy incoming list; later source cards are new intake.
cutoff = datetime.fromisoformat("2026-12-06T06:37:07+00:00").astimezone(timezone.utc)
old = Tender.objects.filter(
    status=Tender.NEW, review=Tender.UNREVIEWED,
    source__in=(Tender.EIS, Tender.EAT), created_at__lt=cutoff,
)
relations = {}
for link in Tender._meta.related_objects:
    model = link.related_model
    if model is TenderHistory:
        continue
    count = model.objects.filter(**{link.field.name + "__in": old}).count()
    if count:
        relations[model._meta.label_lower] = count
index = TenderHistory.objects.exclude(eis_index={})
settings = EisIntakeSettings.objects.filter(pk=1).values("scope", "rules").first()
fingerprint = hashlib.sha256(json.dumps(settings, sort_keys=True, default=str).encode()).hexdigest() if settings else None
print(json.dumps({
    "old_incoming": old.count(),
    "old_incoming_by_source": list(old.values("source").annotate(count=Count("pk"))),
    "old_incoming_with_history": old.filter(history_record__isnull=False).count(),
    "old_incoming_related_rows": relations,
    "new_incoming": Tender.objects.filter(
        status=Tender.NEW, review=Tender.UNREVIEWED,
        source__in=(Tender.EIS, Tender.EAT), created_at__gte=cutoff,
    ).count(),
    "index_rows": index.count(),
    "index_by_source": list(index.values("source").annotate(count=Count("pk"))),
    "history_rows": TenderHistory.objects.count(),
    "completed_cells": list(EisCollectionCell.objects.filter(state="done").values("source").annotate(count=Count("pk"))),
    "filter_fingerprint": fingerprint,
}, sort_keys=True))
