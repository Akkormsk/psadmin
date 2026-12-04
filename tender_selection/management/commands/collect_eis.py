from django.core.management.base import BaseCommand, CommandError
from tender_selection.eis_intake_rules import direct_mode
from tender_selection.models import EisIntakeSettings
import time

class Command(BaseCommand):
    help = "Direct EIS intake (closed until explicitly authorized)."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        if not direct_mode():
            raise CommandError("Direct intake is only available in its designated environment.")
        # Initial interface acceptance: no networking or collection even if someone
        # changes the database flag. The operational worker replaces this gate only
        # after its offline validation.
        config = EisIntakeSettings.load()
        self.stdout.write("EIS collection locked; no upstream requests.")
        if options["watch"]:
            while True:
                time.sleep(60)
