"""Offline release gate for approved direct-source settings and credentials."""
import os
import sys

import django

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

from tender_selection.eis_intake_rules import direct_mode, source_network_enabled
from tender_selection.eis_intake_views import IntakeForm
from tender_selection.intake_registry import adapters, selected
from tender_selection.models import EisIntakeSettings


def main(*, runtime=False):
    missing = [key for key in ("EIS_TOKEN", "EAT_API_TOKEN", "EAT_EXT_SYSTEM") if not os.environ.get(key, "").strip()]
    if missing:
        raise SystemExit("Missing source configuration: " + ", ".join(missing))
    if not direct_mode() or not source_network_enabled():
        raise SystemExit("Direct source mode must be set for the candidate service.")
    cfg = EisIntakeSettings.objects.filter(pk=1).first()
    if not cfg or not cfg.enabled or not cfg.controller.get("activation_verified"):
        raise SystemExit("Production scope and completed provider preflight are required.")
    sources = set(cfg.scope.get("sources", ()))
    known_sources = {adapter.key for adapter in adapters()}
    if (not runtime and sources != known_sources) or not sources <= known_sources:
        raise SystemExit("The approved production scope must list both supported providers.")
    submitted = {**cfg.scope, **cfg.rules, "okpd2": ", ".join(cfg.rules.get("okpd2", []))}
    form = IntakeForm(submitted)
    if not form.is_valid():
        raise SystemExit("Invalid production source settings: " + ", ".join(form.errors))
    blocked = [a.key for a in adapters() if not selected(cfg.scope, a.key) or not a.authorized(cfg.controller)
               or cfg.controller.get("source_faults", {}).get(a.key)]
    if blocked and not runtime:
        raise SystemExit("Source activation not ready: " + ", ".join(blocked))
    print("Source credentials and approved settings are present. No provider requests were sent.")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--runtime"]):
        raise SystemExit("Invalid preflight mode")
    main(runtime=sys.argv[1:] == ["--runtime"])
