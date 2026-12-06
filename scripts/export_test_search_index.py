"""Stream the compact TEST search index to a private server file."""
import hashlib
import json
import os
import sys

import django
from django.core.serializers.json import DjangoJSONEncoder

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

from tender_selection.models import EisIntakeSettings, TenderHistory


INDEX_FIELDS = (
    "source", "law", "purchase_number", "title", "okpd2", "max_price",
    "customer_inn", "region", "purchase_type", "source_url", "published_at",
    "collecting_finished_at", "first_seen_at", "last_seen_at", "eis_index",
    "eis_observed_at", "rule_version", "filtered_out", "reason_code",
    "decision_source", "decision_at",
)


def main():
    config = EisIntakeSettings.objects.filter(pk=1).values("scope", "rules").first()
    if not config:
        raise SystemExit("TEST intake settings are missing.")
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()
    print(json.dumps({"kind": "search_index", "filter_fingerprint": fingerprint}), flush=True)
    records = TenderHistory.objects.exclude(eis_index={}).values(*INDEX_FIELDS).order_by("pk")
    for record in records.iterator():
        print(json.dumps(record, cls=DjangoJSONEncoder, ensure_ascii=False), flush=False)


if __name__ == "__main__":
    main()
