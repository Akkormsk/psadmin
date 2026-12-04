from django.core.management.base import BaseCommand, CommandError
from tender_selection.eis_intake_rules import direct_mode
from tender_selection.models import EisIntakeSettings

class Command(BaseCommand):
    help = "Direct EIS intake; explicit separate enable required."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")
        parser.add_argument("--enable", action="store_true")
        parser.add_argument("--disable", action="store_true")

    def handle(self, *args, **options):
        if not direct_mode():
            raise CommandError("Direct intake is only available in its designated environment.")
        cfg=EisIntakeSettings.load()
        if options["enable"]:
            # Deployment/acceptance does not run this command. Operational
            # release will separately verify token isolation and resource headroom.
            if not cfg.controller.get("activation_verified"):
                raise CommandError("Activation preflight not verified.")
            EisIntakeSettings.objects.filter(pk=1).update(enabled=True)
            self.stdout.write("EIS enabled")
            return
        if options["disable"]:
            EisIntakeSettings.objects.filter(pk=1).update(enabled=False)
            self.stdout.write("EIS disabled")
            return
        from tender_selection.eis_intake_controller import run_controller
        run_controller(watch=options["watch"])
