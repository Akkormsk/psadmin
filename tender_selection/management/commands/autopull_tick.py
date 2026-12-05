from django.core.management.base import BaseCommand

from tender_selection import scheduler
from tender_selection.eis_intake_rules import direct_mode


class Command(BaseCommand):
    help = "Один цикл автосбора для cron: закупки, извещения, документы, итоги, риски, уборка."

    def add_arguments(self, parser):
        parser.add_argument(
            "--secondary-only", action="store_true",
            help="Обновлять сведения по тендерам без первичной загрузки закупок.",
        )

    def handle(self, *args, **options):
        if not scheduler.background_collection_enabled():
            return
        # Price stats have their own cron entry (collect_price_stats), so pick a non-stats tick.
        scheduler._run_once(1, primary=not (options["secondary_only"] or direct_mode()))
