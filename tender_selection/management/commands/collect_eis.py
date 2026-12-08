from django.core.management.base import BaseCommand, CommandError
from tender_selection.eis_intake_rules import direct_mode
from tender_selection.models import EisIntakeSettings

class Command(BaseCommand):
    help = "Direct EIS intake; explicit separate enable required."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")
        parser.add_argument("--manual-at")
        parser.add_argument("--manual-signature")
        parser.add_argument("--manual-lock-fd",type=int)
        parser.add_argument("--enable", action="store_true")
        parser.add_argument("--disable", action="store_true")
        from tender_selection.intake_registry import source_choices
        parser.add_argument("--enable-source",choices=[k for k,_ in source_choices()])
        parser.add_argument("--disable-source",choices=[k for k,_ in source_choices()])

    def handle(self, *args, **options):
        from tender_selection.scheduler import background_collection_enabled
        if options["watch"] and not background_collection_enabled():
            raise CommandError("Фоновый сбор в этом окружении выключен.")

        if not direct_mode():
            raise CommandError("Direct intake is only available in its designated environment.")
        if options["manual_at"]:
            from tender_selection.manual_collection import execute
            if options["watch"] or options["enable"] or options["disable"] or options["enable_source"] or options["disable_source"]:
                raise CommandError("Разовый обход несовместим с изменением режима сбора.")
            return execute(options["manual_at"],options["manual_signature"],options["manual_lock_fd"])
        cfg=EisIntakeSettings.load()
        if options["enable_source"] or options["disable_source"]:
            from django.db import transaction
            key=options["enable_source"] or options["disable_source"]
            with transaction.atomic():
                cfg=EisIntakeSettings.objects.select_for_update().get(pk=1)
                if options["enable_source"] and not cfg.controller.get("activation_verified"):
                    raise CommandError("Activation preflight not verified.")
                sources={**cfg.controller.get("authorized_sources",{}),key:bool(options["enable_source"])}
                faults={**cfg.controller.get("source_faults",{})};faults.pop(key,None)
                cfg.controller={**cfg.controller,"authorized_sources":sources,"source_faults":faults}
                cfg.save(update_fields=["controller"])
            self.stdout.write(f"{key}: authorization updated")
            return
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
        if not options["watch"]:
            return run_controller(watch=False)
        import signal
        from threading import Event
        stopped = Event()
        previous = signal.signal(signal.SIGTERM, lambda *_: stopped.set())
        try:
            return run_controller(watch=True, stop_requested=stopped.is_set)
        finally:
            signal.signal(signal.SIGTERM, previous)
