"""Apply saved TEST intake filters to a migrated release database."""
import json
import os
import sys

import django
from django.db import transaction

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

from tender_selection.eis_intake_rules import default_rules, default_scope
from tender_selection.eis_intake_views import IntakeForm
from tender_selection.models import EisIntakeSettings


def main():
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as saved:
            snapshot = json.load(saved)
    else:
        snapshot = json.load(sys.stdin)
    scope = snapshot["scope"]
    rules = snapshot["rules"]
    if not isinstance(scope, dict) or not isinstance(rules, dict):
        raise SystemExit("Invalid saved TEST filter settings.")
    submitted = {**default_scope(), **scope, **default_rules(), **rules}
    submitted["okpd2"] = ", ".join(submitted["okpd2"])
    form = IntakeForm(submitted)
    if not form.is_valid():
        raise SystemExit("Saved TEST filter settings fail validation.")
    with transaction.atomic():
        config = EisIntakeSettings.objects.select_for_update().filter(pk=1).first()
        if config is None:
            config = EisIntakeSettings(pk=1)
        elif ((config.scope and config.scope != default_scope() and config.scope != scope)
              or (config.rules and config.rules != default_rules() and config.rules != rules)):
            raise SystemExit("Existing intake settings differ from the saved TEST settings.")
        config.scope = scope
        config.rules = rules
        config.save()
    print("Saved TEST intake filters are present in the release database.")


if __name__ == "__main__":
    main()
