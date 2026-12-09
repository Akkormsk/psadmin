from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from openpyxl import load_workbook

from tenders.models import ProcessDefinition, Proposal
from tenders.proposals import apply_proposal
from tenders.services import TenderAIError

COLUMNS = (
    "name", "supplies_input", "performs_production", "terminal_mode",
    "scope_tags", "when_to_use", "when_not_to_use", "parameters",
)
TERMINAL_MAP = {"всегда": "always", "никогда": "never", "иногда": "sometimes"}


def _bool(value):
    return str(value or "").strip().lower() == "да"


def _split(value, sep):
    return [part.strip() for part in str(value or "").split(sep) if part.strip()]


def _row_to_payload(row):
    name, supplies, performs, terminal, scope, when_to, when_not, required = row[:8]
    name = str(name or "").strip()
    if not name:
        return None
    return {
        "name": name,
        "supplies_input": _bool(supplies),
        "performs_production": _bool(performs),
        "terminal_mode": TERMINAL_MAP.get(str(terminal or "").strip().lower(), "sometimes"),
        "scope_tags": _split(scope, ","),
        "when_to_use": str(when_to or "").strip(),
        "when_not_to_use": str(when_not or "").strip(),
        "parameters": {"required": _split(required, ";"), "optional": []},
    }


class Command(BaseCommand):
    """Импорт через существующий Proposal: обновление по PK, создание явно."""
    help = "Импорт этапов из Excel: прежние восемь колонок + ID этапа (число) или NEW для нового."

    def add_arguments(self, parser):
        parser.add_argument("xlsx_path")
        parser.add_argument("--sheet", default=None)

    def handle(self, *args, **options):
        try:
            workbook = load_workbook(options["xlsx_path"], data_only=True)
        except FileNotFoundError:
            raise CommandError(f"Файл не найден: {options['xlsx_path']}")
        sheet = workbook[options["sheet"]] if options["sheet"] else workbook.worksheets[0]
        rows = list(sheet.iter_rows(values_only=True))[1:]  # первая строка — заголовки

        user = get_user_model().objects.filter(is_superuser=True).first()
        if user is None:
            raise CommandError("Не найден ни один суперпользователь — не на кого оформить импорт.")

        created, updated, skipped = 0, 0, 0
        with transaction.atomic():
            for row in rows:
                payload = _row_to_payload(row)
                if payload is None:
                    skipped += 1
                    continue
                identity = str(row[8] or "").strip() if len(row) > 8 else ""
                if identity.upper() == "NEW":
                    if ProcessDefinition.objects.filter(name=payload["name"]).exists():
                        raise CommandError(f"Этап «{payload['name']}» уже существует. Укажите его ID.")
                    kind, values = Proposal.TYPE_CREATE_STAGE, payload
                    existed = False
                else:
                    if not identity.isdigit() or not ProcessDefinition.objects.select_for_update().filter(pk=int(identity)).exists():
                        raise CommandError(f"Для этапа «{payload['name']}» нужен существующий ID или NEW.")
                    kind, values = Proposal.TYPE_UPDATE_STAGE, {"stage_id": int(identity), "fields": payload}
                    existed = True
                proposal = Proposal.objects.create(
                    type=kind, payload=values,
                    summary=f"Импорт из таблицы: «{payload['name']}»",
                    source_text="tenders_stage_catalog_import.xlsx", created_by=user,
                )
                try:
                    apply_proposal(proposal, user)
                except TenderAIError as error:
                    raise CommandError(str(error)) from error
                if existed:
                    updated += 1
                    stage = ProcessDefinition.objects.get(pk=int(identity))
                else:
                    created += 1
                    stage = ProcessDefinition.objects.get(name=payload["name"])
                self.stdout.write(f"{'обновлён' if existed else 'создан'}: {stage.name} (ID {stage.pk})")

        self.stdout.write(self.style.SUCCESS(f"Готово: создано {created}, обновлено {updated}, пропущено {skipped}."))
