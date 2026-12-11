"""Оркестрация выгрузки закупок: тянет страницы через gosplan.iter_purchases,
сохраняет Tender, пишет журнал PullRun.

Первичные условия выполняются API. Вторичный отсев фиксируется при
поступлении; чтение списка не меняет принятое решение.
"""
from __future__ import annotations

import time
import json
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.utils import timezone
from django.db import transaction
from django.db.models import Q

import os

from . import gosplan
from .discovery_feed import discovery_run, publish
from .discovery_cursor import prepare as prepare_discovery, advance as advance_discovery
from .documents import MAX_BYTES, DocumentError, document_extension, extract_preview, fetch_document, preview_parser_version
from .eis_docs import EisDocsError, fetch_document_via_eis
from .models import ContractStat, DocumentPreview, FilterSettings, Organization, PullRun, Tender


RISK_FACTOR_LABELS = (
    ("samples_required", "Требуются образцы или испытания"),
    ("samples_impossible", "Образцы нужны в нереальный срок"),
    ("national_confirmation", "Нацрежим: нужно подтвердить происхождение"),
    ("national_blocked", "Нацрежим: подтверждение недоступно"),
    ("delivery_requests", "Поставка по заявкам заказчика"),
    ("delivery_open_ended", "Поставка по заявкам без ясного срока или объёма"),
    ("samples_none", "Образцы не требуются"),
    ("national_none", "Нацрежим: специальных требований нет"),
    ("national_advantage", "Нацрежим: преимущество"),
    ("delivery_one_time", "Разовая поставка"),
    ("penalties_standard", "Стандартная ответственность"),
    ("penalties_enhanced", "Дополнительная / повышенная ответственность"),
)
RISK_LEVEL_CHOICES = (("low", "низкий"), ("medium", "средний"), ("high", "высокий"))
EVALUATION_NUMBERS = (
    ("risk_warning_days", "Короткий срок", int, 1, 365),
    ("risk_critical_days", "Критический срок", int, 1, 365),
    ("roi_good_percent", "ROI зелёной зоны", Decimal, 0, 1000),
    ("roi_thin_percent", "ROI жёлтой зоны", Decimal, 0, 1000),
    ("vat_rate", "НДС", Decimal, 0, 50),
    ("default_reduction_percent", "Снижение по умолчанию", Decimal, 0, 100),
    ("stats_target_count", "Похожих закупок для прогноза", int, 1, 100),
    ("stats_min_samples", "Минимум закупок для прогноза", int, 1, 100),
    ("reduction_hint_min", "Подсказка снижения не меньше", int, 0, 100),
    ("reduction_hint_max", "Подсказка снижения не больше", int, 0, 100),
    ("incoming_ttl_days", "Перепроверять сроки после дедлайна, дней", int, 1, 365),
)
_TENDER_SETTINGS_FIELDS = ("roi_good_percent", "roi_thin_percent", "vat_rate", "default_reduction_percent")

logger = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
UTC = ZoneInfo("UTC")


def visible_found_tenders(queryset, *, show_all=False, include_board_pins=False, **_legacy_unused):
    """Read persisted admission; never repeat primary or secondary filtering."""
    now = timezone.now()
    expired = 0
    # Auto exclusion is an admission decision, not a manual archive. Apply
    # it only to unworked incoming cards; trading and execution are untouched.
    from .models import TenderHistory
    excluded_ids = TenderHistory.objects.filter(tender__isnull=False, decision_source="auto",
        filter_snapshot__intake__admitted=False).values("tender_id")
    excluded = Q(status=Tender.NEW, review=Tender.UNREVIEWED, outcome_status=Tender.OUTCOME_DRAFT,
                 estimates__isnull=True, pk__in=excluded_ids)
    hidden = queryset.filter(excluded).count()
    queryset = queryset.exclude(excluded)
    if not show_all:
        expired_filter = Q(collecting_finished_at__lt=now, restored_at__isnull=True)
        if include_board_pins:
            expired_filter &= ~Q(kanban_visible_until__gt=now)
        expired = queryset.filter(expired_filter).count()
        queryset = queryset.exclude(expired_filter)
    rows = list(queryset)
    for tender in rows:
        tender.match_hits = []
        tender.filtered_out = False
    return rows, hidden, expired


def visible_incoming_tender_queryset():
    """The same current incoming-tender selection shown by the site's list."""
    rows, _hidden, _expired = visible_found_tenders(
        Tender.objects.filter(status=Tender.NEW, review=Tender.UNREVIEWED),
    )
    return Tender.objects.filter(pk__in=[tender.pk for tender in rows])


def clear_tender_document_previews(tender) -> None:
    """Retain source evidence and manual file replacements when a tender is hidden."""
    return None

# служебные слова в названии организации -> в аббревиатуру / выкинуть
_ORG_ABBR = [
    ("федеральное государственное бюджетное образовательное учреждение высшего образования", "ФГБОУ ВО"),
    ("федеральное государственное бюджетное учреждение", "ФГБУ"),
    ("федеральное государственное казенное учреждение", "ФГКУ"),
    ("государственное бюджетное учреждение здравоохранения", "ГБУЗ"),
    ("государственное бюджетное профессиональное образовательное учреждение", "ГБПОУ"),
    ("государственное бюджетное общеобразовательное учреждение", "ГБОУ"),
    ("государственное бюджетное учреждение", "ГБУ"),
    ("государственное автономное учреждение", "ГАУ"),
    ("муниципальное бюджетное учреждение", "МБУ"),
    ("муниципальное казенное учреждение", "МКУ"),
    ("муниципальное автономное учреждение", "МАУ"),
    ("администрация", "Администрация"),
]

# ОКПД2-группы, смежные с профилем ПСОДИН. Заказчики часто ставят код небрежно —
# берём широкие группы, лучше поймать лишнее, чем упустить нужное.
# (code, человекочитаемая метка) — метки показываются галочками в настройках.
CATEGORY_GROUPS = [
    # 18.1 и 14.1 ниже раньше стояли группой (4 символа: "18.1"/"14.1"), а не
    # классом (5 символов) — Госплан такой код молча не находит вообще (0
    # результатов всегда), хотя в своём же коде мы матчим их как префикс.
    # Разбито на реальные классы того же уровня, что и остальной список.
    ("18.12", "Полиграфия и печать (прочая печатная продукция, бланки)"),
    ("18.13", "Полиграфия: допечатная подготовка"),
    ("18.14", "Полиграфия: брошюровка, переплёт, отделка"),
    ("58.19", "Печатная продукция (открытки, календари, бланки)"),
    ("17.23", "Канцелярия бумажная"),
    ("32.99", "Прочие изделия (ручки, зонты, брелоки, флешки)"),
    ("32.13", "Значки, бижутерия"),
    ("32.40", "Игры и игрушки"),
    ("22.29", "Пластик (бейджи, магниты, папки)"),
    ("23.13", "Стекло (бокалы, кружки)"),
    ("23.41", "Керамика (кружки, посуда)"),
    ("25.99", "Металлоизделия (фляги, сувениры)"),
    ("13.92", "Готовый текстиль (бельё, шторы, флаги)"),
    ("13.99", "Прочий текстиль"),
    ("14.13", "Одежда (футболки, поло, рубашки)"),
    ("14.19", "Аксессуары одежды (кепки, шарфы, перчатки)"),
    ("14.39", "Трикотаж (джемперы, свитшоты)"),
    ("15.12", "Сумки, чемоданы"),
]
DEFAULT_OKPD2 = [code for code, _ in CATEGORY_GROUPS]

# Generic grouping; discovery passes size=1 as required by the purchases API.
def _chunk(items, size=5):
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def effective_okpd2(settings) -> list[str]:
    return list(settings.okpd2_codes) if settings.okpd2_codes else DEFAULT_OKPD2


def effective_sources(settings):
    return settings.sources or [Tender.EIS, Tender.EAT]


def effective_laws(settings) -> list[str]:
    return [law for law in (settings.laws or ["fz44"]) if law in {"fz44", "fz223"}]


# Совместимость со старым кодом/тестами.
TARGETED_OKPD2 = DEFAULT_OKPD2
TARGETED_OKPD2_BATCHES = _chunk(DEFAULT_OKPD2)


def tender_anchor_for(law: str, purchase_number: str) -> Tender:
    """Вернуть единый Tender для закупки независимо от её текущей стадии."""
    return Tender.objects.get_or_create(law=law, purchase_number=purchase_number)[0]


def _parse_dt(value):
    """API отдаёт время в UTC без пометки зоны. Возвращаем aware datetime (UTC)."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _parse_date(value):
    """Контракт отдаёт даты без времени ("2026-05-28")."""
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def _parse_price(value):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _record_to_fields(record: dict, pulled_at, law: str) -> dict:
    # 44-ФЗ: customers[] / responsible / collecting_finished_at
    # 223-ФЗ: customer (строка) / placer / submission_close_at
    customers = record.get("customers") or ([record["customer"]] if record.get("customer") else [])
    close = record.get("collecting_finished_at") or record.get("submission_close_at")
    number = str(record.get("purchase_number") or "").strip()
    return {
        "object_info": record.get("object_info") or "",
        "title": gosplan.clean_title(record.get("object_info") or ""),
        "max_price": _parse_price(record.get("max_price")),
        "currency_code": record.get("currency_code") or "",
        "customer_inn": customers[0] if customers else "",
        "region": record.get("region"),
        "stage": record.get("stage"),
        "purchase_type": record.get("purchase_type") or "",
        "okpd2": record.get("okpd2") or [],
        "published_at": _parse_dt(record.get("published_at")),
        "collecting_finished_at": _parse_dt(close),
        "eis_url": gosplan.eis_url(number, record.get("purchase_type") or "") if law == "fz44"
        else f"https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html?regNumber={number}",
        "raw": record,
        "last_pulled_at": pulled_at,
    }


def build_params(*, days: int, stage: int | None, min_price, regions=None, law: str = "fz44", now=None) -> dict:
    now_msk = (now or timezone.now()).astimezone(MSK)
    since = (now_msk - timedelta(days=days)).replace(microsecond=0)
    params = {
        "sort": "published_at_desc",
        "published_after": since.isoformat(),
        "published_before": now_msk.replace(microsecond=0).isoformat(),
    }
    if stage is not None and law == "fz44":
        params["stage"] = stage
    if min_price is not None:
        params["max_price_ge"] = float(min_price)
    if regions:
        params["region"] = [int(r) for r in regions]
    return params


def _risk_eligible(tender) -> bool:
    # Плюс-слова и минимальную цену не проверяем: тендер уже вручную переведён в «Оценку».
    return (
        tender.law == "fz44" and tender.source == Tender.EIS
        # риск не считаем, пока тендер не дошёл до «Проверки» — на «Входящих»
        # ещё не решили, что он вообще стоит внимания
        and tender.review != Tender.UNREVIEWED
        and (tender.collecting_finished_at is None or tender.collecting_finished_at >= timezone.now())
    )


@discovery_run
def run_pull(
    *,
    days: int | None = None,
    stage: int | str | None = "configured",
    min_price=None,
    classifiers=None,
    classifier_batches=None,
    laws=None,
    regions=None,
    max_requests: int | None = None,
    max_seconds: float | None = None,
) -> PullRun:
    settings = FilterSettings.load()
    if os.getenv("GOSPLAN_API_DISABLED") == "1":
        return PullRun.objects.create(started_at=timezone.now(), finished_at=timezone.now(), ok=True,
            params={"source": "eis", "paused": True, "disabled": True})
    if Tender.EIS not in effective_sources(settings):
        return PullRun.objects.create(started_at=timezone.now(), finished_at=timezone.now(), ok=True, params={"source": "eis", "disabled": True})
    from .primary_search import build_primary_params, split_primary_requests
    if min_price is None:
        min_price = settings.min_price
    if regions is None:
        regions = settings.regions
    laws = laws or effective_laws(settings)
    if classifier_batches:
        batches = [[code] for batch in classifier_batches for code in batch]
    elif classifiers is not None:
        batches = _chunk(classifiers, 1)
    else:
        batches = _chunk(settings.okpd2_codes or [], 1)
    batches = batches or [[]]

    run = PullRun.objects.create(
        started_at=timezone.now(),
        params={"days": days, "min_price": float(min_price or 0), "laws": laws, "regions": list(regions or []),
                "okpd2": [c for b in batches for c in b]},
    )
    stats = {"requests": 0, "records": 0}
    deadline = time.monotonic() + max_seconds if max_seconds is not None else None

    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise gosplan.GosplanError("Проверка остановлена по времени; полнота не подтверждена")

    def _on_request(_request_no, got):
        stats["requests"] += 1
        stats["records"] += got
        run.requests_made = stats["requests"]
        run.records_received = stats["records"]
        run.created_count, run.updated_count = created, updated
        run.save(update_fields=["requests_made", "records_received", "created_count", "updated_count"])
        check_deadline()

    created = updated = 0
    triage_ids = []
    v2_candidate_ids = []
    seen: set[str] = set()
    bases = {law: build_primary_params(settings, law, run.started_at) for law in laws}
    for base in bases.values():
        base["max_price_ge"] = str(min_price)
        if regions:
            base["region"] = [int(r) for r in regions]
        else:
            base.pop("region", None)
        if days is not None:
            base["published_after"] = (run.started_at - timedelta(days=days)).isoformat()
        if stage != "configured":
            if stage is None:
                base.pop("stage", None)
            else:
                base["stage"] = [str(stage)]
    # Interleave categories/laws within each OR group, rather than exhaust all
    # words for the first category before reaching the other categories.
    plans = {law: split_primary_requests(bases[law], settings.include_words, law) for law in laws}
    jobs = [(law, batch, plans[law][index])
            for index in range(max(len(groups) for groups in plans.values()))
            for batch in batches for law in laws if index < len(plans[law])]
    import hashlib
    stable = {law: {k: v for k, v in base.items() if k != "published_before"} for law, base in bases.items()}
    run.params["filter_config_version"] = hashlib.sha256(json.dumps({"queries": stable, "classifiers": batches}, sort_keys=True).encode()).hexdigest()
    run.params.update({"windows": bases, "queries": [], "jobs_total": len(jobs), "jobs_completed": 0, "complete": False})
    run.save(update_fields=["params"])
    try:
        for step, (law, batch, base) in enumerate(jobs):
            check_deadline()
            remaining = None if max_requests is None else max_requests - stats["requests"]
            if remaining is not None and remaining <= 0:
                raise gosplan.GosplanError("Бюджет обхода исчерпан; полнота не подтверждена")
            if step and stats["requests"]:
                time.sleep(gosplan.THROTTLE_SECONDS)
            params = {**base}
            if batch:
                params["classifier"] = batch
            cursor_key, params = prepare_discovery(law, params, days,
                filter_version=settings.primary_filters, through_at=run.started_at)
            for record in gosplan.iter_purchases(
                params=params, law=law, max_requests=remaining, on_request=_on_request, deadline=deadline
            ):
                number = str(record.get("purchase_number") or "").strip()
                if not number or (law, number) in seen:
                    continue
                seen.add((law, number))
                if Tender.objects.filter(law=law, purchase_number=number).exclude(source=Tender.EIS).exists():
                    raise gosplan.GosplanError("Коллизия номера другого источника; карточка не перезаписана")
                publish(record, law)
                with transaction.atomic():
                    tender, is_created = Tender.objects.update_or_create(
                        law=law,
                        purchase_number=number, source=Tender.EIS,
                        defaults=_record_to_fields(record, run.started_at, law),
                    )
                    from .intake import decide
                    admitted = decide(tender.pk, settings, existing=not is_created, primary_context={
                        "source": "gosplan", "law": law, "query": params,
                        "filter_config_version": run.params["filter_config_version"],
                    })
                created += int(is_created)
                updated += int(not is_created)
                if not admitted:
                    continue
                if is_created and (os.getenv("TENDER_DISCOVERY_ROLE") != "collector" or "updated_after" in params):
                    triage_ids.append(tender.pk)
                if os.getenv("TENDER_DISCOVERY_ROLE") != "collector" or "updated_after" in params:
                    v2_candidate_ids.append(tender.pk)
            advance_discovery(cursor_key, run.started_at.replace(microsecond=0))
            run.params["queries"].append({"key": cursor_key, "law": law,
                **{key: value for key, value in params.items() if key.endswith("_after") or key.endswith("_before")}})
            run.params["jobs_completed"] += 1
            run.save(update_fields=["params"])
        run.params["complete"] = True
        run.ok = True
    except gosplan.GosplanError as exc:
        run.error = str(exc)
        run.ok = False
    except Exception:
        logger.exception("Discovery failed while saving primary data or admission")
        run.error = "Не удалось сохранить данные/решение; полнота не подтверждена"
        run.ok = False

    run.finished_at = timezone.now()
    run.requests_made = stats["requests"]
    run.records_received = stats["records"]
    run.created_count = created
    run.updated_count = updated
    run.duration_seconds = round((run.finished_at - run.started_at).total_seconds(), 1)
    run.save()

    if run.ok and os.getenv("TENDER_DISCOVERY_ENRICH_AFTER_PULL", "1") != "0":
        from .profile_triage import start_profile_triage_in_background
        from tenders.calculation_v2_pipeline import trigger_visible_tender

        if triage_ids:
            start_profile_triage_in_background(triage_ids)
        for tender in Tender.objects.filter(pk__in=set(v2_candidate_ids)):
            trigger_visible_tender(tender)

    return run


@discovery_run
def run_keyword_pull(
    *, days=None, min_price=None, regions=None, max_requests: int | None = None,
    per_word_requests: int | None = None, pause: float = None,
) -> PullRun:
    """Compatibility entry point: words are now part of run_pull, never a second sweep."""
    return PullRun.objects.create(started_at=timezone.now(), finished_at=timezone.now(), ok=True,
                                  params={"merged_into_primary": True})


def _fetch_doc_bytes(tender, url, name, *, timeout=None, archive_timeout=None, direct_timeout=15):
    """Официальный канал ЕИС первым (сеть с сервера есть), прямая ссылка — подстраховка
    на случай проблем с токеном/лимитом. Общее для просмотра, захода внутрь архива и
    оценки рисков — каждый раз нужен весь файл заново, кэшируется только итог разбора.

    По умолчанию — обычные таймауты (интерактивный просмотр документа, где важнее
    дождаться реального ответа). Автооценка риска зовёт с timeout/archive_timeout
    покороче — там важнее быстро понять, что ЕИС недоступен, и уйти в аварийный режим."""
    if tender.source == Tender.EAT:
        raise DocumentError("Документ ЕАТ требует отдельного канала скачивания; запрос в ЕИС не отправлен.")
    eis_kwargs = {}
    if timeout is not None:
        eis_kwargs["timeout"] = timeout
    if archive_timeout is not None:
        eis_kwargs["archive_timeout"] = archive_timeout
    try:
        return fetch_document_via_eis(tender.purchase_number, name, **eis_kwargs)
    except EisDocsError as eis_exc:
        try:
            return fetch_document(url, timeout=direct_timeout)
        except DocumentError as direct_exc:
            raise DocumentError(f"{eis_exc} Прямая ссылка тоже не сработала: {direct_exc}") from direct_exc


def store_document_preview(url, name, data: bytes, *, tender) -> dict:
    """Run the site's document parser and persist its preview cache once."""
    from hashlib import sha256
    from tenders.tender_data import publish_document_preview
    content_hash = sha256(data).hexdigest()
    parser_version = preview_parser_version(name)
    cached = DocumentPreview.objects.filter(url=url, content_hash=content_hash, parser_version=parser_version).first()
    if cached and _preview_needs_upgrade(cached.kind, cached.html, name):
        cached = None
    result = ({'kind': cached.kind, 'html': cached.html, 'error': cached.error} if cached else
              extract_preview(data, name, read_archive=True))
    publish_document_preview(tender, url, name, result, content_hash=content_hash, parser_version=parser_version)
    return result


def _tender_documents(user, tender_id):
    """Resolve tender attachments under the same access rule as its screen."""
    _require_tender_admin(user)
    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None:
        raise ValueError("Тендер не найден")
    from .notification import parse_notification

    documents = parse_notification(tender.notification_raw).get("documents", []) if tender.notification_raw else []
    return tender, documents


def list_tender_documents(user, tender_id):
    """Return the visible attachment list without fetching or parsing file contents."""
    tender, documents = _tender_documents(user, tender_id)
    return {
        "tender_id": tender.pk,
        "documents": [{
            "index": document["index"], "name": document["name"], "kind": document["kind"],
            "size_kb": document["size_kb"], "url": document["url"],
        } for document in documents],
    }


def _tender_document(user, tender_id, document_index):
    """Resolve one visible tender attachment under the same access rule as its screen."""
    if not isinstance(document_index, int) or isinstance(document_index, bool):
        raise ValueError("Неверный номер документа")
    tender, documents = _tender_documents(user, tender_id)
    if not 0 <= document_index < len(documents):
        raise ValueError("Документ не найден")
    document = documents[document_index]
    url, name = str(document.get("url", "")), str(document.get("name", ""))
    if not url or not name:
        raise ValueError("Документ не содержит ссылки или имени")
    return tender, url, name


def _document_result(name, result):
    return {
        "name": name, "kind": result.get("kind", ""), "html": result.get("html", ""),
        "error": result.get("error", ""), "zip_entries": result.get("zip_entries", []),
    }


def preview_tender_document(user, tender_id, document_index, *, refresh=False, browse_archive=False):
    """Use the same fetch, parse and cache workflow as the tender document button."""
    tender, url, name = _tender_document(user, tender_id, document_index)
    if browse_archive:
        try:
            return _document_result(name, extract_preview(_fetch_doc_bytes(tender, url, name), name, browse_archive=True))
        except DocumentError as exc:
            return _document_result(name, {"error": str(exc)})
    from tenders.tender_data import document_preview_map
    cached = document_preview_map(tender, [url]).get(url)
    if cached and not refresh and not _preview_needs_upgrade(cached.kind, cached.html, name):
        return _document_result(name, {"kind": cached.kind, "html": cached.html, "error": cached.error})
    if tender.status == Tender.DISMISSED:
        return _document_result(name, {'error': 'Содержимое не сохранено. Для обновления верните тендер в работу.'})
    try:
        result = store_document_preview(url, name, _fetch_doc_bytes(tender, url, name), tender=tender)
    except DocumentError as exc:
        return _document_result(name, {"error": str(exc)})
    return _document_result(name, result)


def upload_tender_document_preview(user, tender_id, document_index, content):
    """Parse a manually supplied replacement file for an existing tender attachment."""
    tender, url, name = _tender_document(user, tender_id, document_index)
    if not isinstance(content, bytes) or not content:
        raise ValueError("Файл не выбран")
    if len(content) > MAX_BYTES:
        raise ValueError("Файл слишком большой для предпросмотра")
    return _document_result(name, store_document_preview(url, name, content, tender=tender))


def document_html(tender, url, name, **fetch_kwargs) -> str:
    """Разобранный документ извещения: из кэша предпросмотра, иначе с ЕИС — и сразу в кэш,
    чтобы следующий просмотр или оценка рисков не ходили в ЕИС повторно.
    Скачанный, но нечитаемый файл (архив, битый .doc) тоже в кэше — с пустым HTML,
    повторно за ним не ходим. DocumentError — документ сейчас не получить."""
    from tenders.tender_data import document_preview_map
    cached = document_preview_map(tender, [url]).get(url)
    if cached:
        if tender.status == Tender.DISMISSED or not _preview_needs_upgrade(cached.kind, cached.html, name):
            return cached.html
        return documents_html(tender, [{"url": url, "name": name}], **fetch_kwargs).get(url, cached.html)
    if tender.status == Tender.DISMISSED:
        return ''
    return store_document_preview(url, name, _fetch_doc_bytes(tender, url, name, **fetch_kwargs), tender=tender).get('html', '')


def _preview_needs_upgrade(kind, html, name=''):
    odt_as_archive = kind in {'zip', 'zip-content'} and document_extension(name) == 'odt'
    return odt_as_archive or (kind in {"jpg", "jpeg", "png", "webp", "bmp", "gif", "tif", "tiff"} and not html) or (kind == "pdf" and ('unreadable-page' in html or "Страница без текстового слоя" in html)) or kind == "zip" or (kind == "zip-content" and 'data-document-archive-version="3"' not in html) or (kind == "doc" and bool(html) and "ts-doc-page" not in html)


def documents_html(tender, documents: list[dict], **fetch_kwargs) -> dict[str, str]:
    """{url: HTML} для нескольких документов: кэш, остальное с ЕИС параллельно.
    В потоках только сеть — база читается и пишется в вызывающем потоке."""
    from concurrent.futures import ThreadPoolExecutor
    from tenders.tender_data import document_preview_map, record_document_error

    previews = document_preview_map(tender, [doc['url'] for doc in documents])
    names = {doc['url']: doc.get('name', '') for doc in documents}
    htmls = {
        url: preview.html for url, preview in previews.items()
        if tender.status == Tender.DISMISSED or not _preview_needs_upgrade(preview.kind, preview.html, names.get(url, ''))
    }
    if tender.status == Tender.DISMISSED:
        return htmls
    existing = set(previews)
    missing = [doc for doc in documents if doc["url"] not in htmls]

    def fetch_one(doc):
        try:
            return doc, _fetch_doc_bytes(tender, doc["url"], doc["name"], **fetch_kwargs), ""
        except DocumentError as exc:
            return doc, None, str(exc)

    if missing:
        with ThreadPoolExecutor(max_workers=len(missing)) as pool:
            fetched = list(pool.map(fetch_one, missing))
        for doc, data, error in fetched:
            if error and doc["url"] in existing:
                record_document_error(tender, doc['url'], error)
            if data is not None:
                result = store_document_preview(doc['url'], doc['name'], data, tender=tender)
                if doc["url"] in existing and not result.get("html"):
                    record_document_error(tender, doc['url'], result.get('error') or 'Не удалось обновить документ')
                    continue  # Keep usable legacy evidence when conversion/download fails.
                htmls[doc["url"]] = result.get('html', '')
    return htmls


def notification_for(tender, *, force: bool = False) -> dict | None:
    """Извещение по тендеру: из кэша, иначе один запрос к API. Возвращает сырой payload.

    Побочно кладёт имя/город заказчика в кэш Organization — список это подхватит без
    отдельных запросов.
    """
    if tender.status == Tender.DISMISSED:
        return tender.notification_raw or None
    if tender.source == Tender.EAT:
        return tender.notification_raw or None
    if tender.law != "fz44":
        return None
    if tender.notification_raw and not force:
        return tender.notification_raw
    try:
        payload = gosplan.fetch_notification(tender.purchase_number)
    except gosplan.GosplanError as exc:
        # Время последней попытки нужно для повторов, но не является признаком,
        # что данных в ЕИС нет: 429 и сетевые сбои здесь обычны.
        tender.notification_checked_at = timezone.now()
        tender.notification_error = str(exc)[:300]
        tender.save(update_fields=["notification_checked_at", "notification_error"])
        return tender.notification_raw or None
    from .notification import parse_notification
    old_card = parse_notification(tender.notification_raw) if tender.notification_raw else {}
    new_card = parse_notification(payload) if isinstance(payload, dict) and isinstance(payload.get("source"), dict) else {}
    incomplete = not new_card or not payload.get("source") or (old_card.get("items") and not new_card.get("items")) or (old_card.get("documents") and not new_card.get("documents"))
    if incomplete:
        tender.notification_checked_at = timezone.now()
        tender.notification_error = "Источник вернул неполные данные; сохранённое извещение не заменено."
        tender.save(update_fields=["notification_checked_at", "notification_error"])
        return tender.notification_raw or None
    changed_profile_input = tender.notification_raw != payload
    tender.notification_raw = payload
    if changed_profile_input:
        tender.profile_assessment = {}
        tender.profile_checked_at = None
        from tenders.tender_data import invalidate_analysis
        invalidate_analysis(tender, kind='profile')
    tender.notification_checked_at = timezone.now()
    tender.notification_error = ""
    tender.save(update_fields=["notification_raw", "notification_checked_at", "notification_error", "profile_assessment", "profile_checked_at"])
    if changed_profile_input:
        from tenders.tender_data import mark_tender_inputs_changed
        mark_tender_inputs_changed(tender)
    from tenders.calculation_v2_pipeline import trigger_visible_tender
    trigger_visible_tender(tender)

    resp_org = (
        (payload.get("source") or {}).get("purchaseResponsibleInfo") or {}
    ).get("responsibleOrgInfo") or {}
    inn = (resp_org.get("INN") or tender.customer_inn or "").strip()
    if inn and resp_org.get("fullName"):
        org, _ = Organization.objects.get_or_create(inn=inn)
        org.name = _short_org_name(resp_org.get("fullName", ""))
        org.save(update_fields=["name", "checked_at"])
    return payload


DOCUMENT_PREFETCH_PAUSE_SECONDS = 10


def _secondary_working(query):
    """Direct mode: background point requests only for our active pipeline."""
    from .eis_intake_rules import direct_mode
    if not direct_mode():
        return query
    return query.filter(Q(status=Tender.NEW,review=Tender.INTERESTING)|Q(status=Tender.PUSHED),
                        archived_at__isnull=True).exclude(outcome_status__in=(Tender.OUTCOME_WON,Tender.OUTCOME_LOST,Tender.OUTCOME_NOT_PARTICIPATED))


def retry_pending_documents(*, limit: int = 8, pause: float = DOCUMENT_PREFETCH_PAUSE_SECONDS) -> tuple[int, int]:
    """Фоновая докачка документов для общего кэша,
    у тендеров с ещё открытым приёмом заявок — ближайший срок подачи первым. К моменту
    перевода в «Оценку» документы уже в кэше, и оценка не зависит от того, отвечает ли
    ЕИС прямо сейчас. Пауза между документами — ЕИС сбрасывает соединения при частых
    запросах с одного IP.

    Возвращает (сколько документов пробовали, сколько удалось)."""
    from .notification import parse_notification

    tenders = (
        _secondary_working(Tender.objects.filter(law="fz44", source=Tender.EIS, collecting_finished_at__gte=timezone.now()))
        .exclude(status=Tender.DISMISSED).exclude(notification_raw={})
        .order_by("collecting_finished_at")
    )
    attempted = succeeded = 0
    for tender in tenders.iterator():
        docs = [
            doc for doc in parse_notification(tender.notification_raw).get("documents", [])
            if doc.get("url") and not DocumentPreview.objects.filter(url=doc["url"]).exists()
        ]
        for doc in docs:
            if attempted >= limit:
                return attempted, succeeded
            if attempted:
                time.sleep(pause)
            attempted += 1
            try:
                document_html(tender, doc["url"], doc["name"])
                succeeded += 1
            except DocumentError:
                continue  # сетевой сбой — не кэшируем, попробуем в следующий тик
    return attempted, succeeded


NOTIFICATION_RETRY_COOLDOWN = timedelta(hours=2)


def retry_pending_notifications(*, limit: int = 10, recent: int = 300) -> tuple[int, int]:
    """Фоновая догрузка извещений для свежих 44-ФЗ тендеров, у которых ещё не было ни
    одной попытки. Без этого шага notification_for() вызывается только по клику
    «Открыть тендер» — новый тендер после выгрузки так и остаётся без извещения (товары,
    документы) неопределённо долго, а бейдж «⚠ нет данных» в списке (notification_missing,
    views.py) видит это как «попытка была и провалилась», хотя попытки не было вовсе.
    Идёт мелкими порциями по тому же паттерну, что retry_pending_documents.

    Возвращает (сколько тендеров пробовали, сколько удалось)."""
    now = timezone.now()
    never_checked = Q(notification_checked_at__isnull=True)
    # Бесплатный ГосПлан часто отвечает 429 — неудачную попытку повторяем, пока приём заявок открыт.
    failed_earlier = Q(
        notification_raw={},
        notification_checked_at__lt=now - NOTIFICATION_RETRY_COOLDOWN,
        collecting_finished_at__gte=now,
    )
    attempted = succeeded = 0
    tenders = (
        _secondary_working(Tender.objects.filter(never_checked | failed_earlier, law="fz44", source=Tender.EIS))
        .order_by("-last_pulled_at")[:recent]
    )
    for tender in tenders:
        if attempted >= limit:
            break
        attempted += 1
        if notification_for(tender):
            succeeded += 1
    return attempted, succeeded


def retry_pending_deadlines(*, limit: int = 10, pause: float = None) -> tuple[int, int]:
    """Тендер, выпавший из окна публикации (window_days у сбора), больше никогда
    не запрашивается обычным run_pull — продление срока подачи заказчиком
    иначе остаётся незамеченным навсегда, и тендер тихо пропадает из
    «Входящих» (список прячет всё с истёкшим сроком) и потом из архива
    (purge_stale, через incoming_ttl_days). Один контрольный запрос по
    номеру перед этим — вдруг заказчик продлил приём заявок.

    Возвращает (сколько тендеров проверили, у скольких срок и правда продлён)."""
    if pause is None:
        pause = gosplan.THROTTLE_SECONDS
    now = timezone.now()
    settings = FilterSettings.load()
    from .eis_intake_rules import direct_mode
    base=Tender.objects.filter(law="fz44",source=Tender.EIS,
        collecting_finished_at__lt=now,collecting_finished_at__gte=now-timedelta(days=settings.incoming_ttl_days))
    if direct_mode():
        base=_secondary_working(base)
    else:
        base=base.filter(status=Tender.NEW,review=Tender.UNREVIEWED)
    tenders=base.order_by("-collecting_finished_at")[:limit]

    attempted = succeeded = 0
    for tender in tenders:
        if attempted:
            time.sleep(pause)
        attempted += 1
        try:
            payload = gosplan.fetch_purchase(tender.purchase_number)
        except gosplan.GosplanError:
            logger.exception("Deadline recheck failed for tender %s", tender.purchase_number)
            continue
        if not payload:
            continue
        new_deadline = _record_to_fields(payload, now, "fz44")["collecting_finished_at"]
        if new_deadline and new_deadline > tender.collecting_finished_at:
            tender.collecting_finished_at = new_deadline
            tender.save(update_fields=["collecting_finished_at"])
            succeeded += 1
    return attempted, succeeded


def purge_stale() -> dict:
    """Deadline cleanup only; never re-read primary or negative words."""
    now = timezone.now()
    from .intake import expire_incoming
    archived_incoming = expire_incoming()
    expired_incoming = 0
    with transaction.atomic():
        archived_evaluation = Tender.objects.filter(
            status=Tender.NEW, review=Tender.INTERESTING,
            collecting_finished_at__lt=now, restored_at__isnull=True,
        ).exclude(kanban_visible_until__gt=now).update(status=Tender.DISMISSED, archived_at=now, archived_from_stage="evaluation")
        archived_calculation = Tender.objects.filter(
            status=Tender.PUSHED,
            outcome_status=Tender.OUTCOME_DRAFT,
            collecting_finished_at__lt=now, restored_at__isnull=True,
        ).exclude(kanban_visible_until__gt=now).update(status=Tender.DISMISSED, archived_at=now, archived_from_stage="calculation")
        archived_calculation += Tender.objects.filter(
            status=Tender.PUSHED, outcome_status=Tender.OUTCOME_NOT_PARTICIPATED,
            collecting_finished_at__lt=now, restored_at__isnull=True,
        ).exclude(kanban_visible_until__gt=now).update(
            status=Tender.DISMISSED, archived_at=now, archived_from_stage="not_participated",
        )
    return {
        "expired_incoming": expired_incoming, "archived_incoming": archived_incoming,
        "archived_evaluation": archived_evaluation, "archived_calculation": archived_calculation,
    }


_EXTRAS_TTL = timedelta(hours=6)
_EXTRAS_ACTIVE_WINDOW = timedelta(days=45)  # после закрытия приёма новые разъяснения/жалобы ещё возможны


def extras_need_refresh(tender, *, force: bool = False) -> bool:
    if tender.law != "fz44" or tender.source == Tender.EAT:
        return False

    now = timezone.now()
    checked = tender.extras_checked_at
    if checked is None or force:
        return True
    elif now - checked <= _EXTRAS_TTL:
        return False
    deadline = tender.collecting_finished_at
    return deadline is None or now - deadline <= _EXTRAS_ACTIVE_WINDOW


def extras_for(tender, *, force: bool = False) -> tuple[list, list]:
    """(разъяснения, жалобы) для карточки. Только 44-ФЗ.

    Первый заход — всегда запрос (2 обращения к API). Повторный — обновляем, только
    пока закупка «живая» (приём заявок не закрыт или закрыт недавно) и кэш устарел.
    Сбой любого из запросов не роняет страницу — отдаём что было.
    """
    if tender.law != "fz44":
        return [], []

    if not extras_need_refresh(tender, force=force):
        return tender.clarifications_raw or [], tender.complaints_raw or []

    now = timezone.now()
    clar = tender.clarifications_raw or []
    comp = tender.complaints_raw or []
    got_any = False
    try:
        clar = gosplan.fetch_clarifications(tender.purchase_number)
        got_any = True
    except gosplan.GosplanError:
        pass
    try:
        comp = gosplan.fetch_complaints(tender.purchase_number)
        got_any = True
    except gosplan.GosplanError:
        pass

    if got_any:
        tender.clarifications_raw = clar
        tender.complaints_raw = comp
        tender.extras_checked_at = now
        tender.save(update_fields=["clarifications_raw", "complaints_raw", "extras_checked_at"])
    return clar, comp


def start_extras_refresh_in_background(tender_id: int, *, force: bool = False) -> None:
    """Обновляет второстепенные сведения ЕИС, не задерживая открытие карточки."""
    import threading

    from django.db import close_old_connections

    def _job():
        close_old_connections()
        try:
            extras_for(Tender.objects.get(pk=tender_id), force=force)
        except Tender.DoesNotExist:
            pass
        except Exception:
            logger.exception("Фоновое обновление сведений ЕИС не удалось для тендера %s", tender_id)
        finally:
            close_old_connections()

    threading.Thread(target=_job, daemon=True).start()


def _classify(facts) -> dict:
    from .risk_policy import classify_risk

    settings = FilterSettings.load()
    return classify_risk(
        facts, warning_days=settings.risk_warning_days, critical_days=settings.risk_critical_days,
        levels=settings.risk_factor_levels,
    )


def _risk_input_fingerprint(tender):
    # Risk depends on notice and document versions, not on mutable goods,
    # accepted specification, route or item-binding state.
    from tenders.source_memory import signature
    from tenders.tender_data import document_preview_map
    from .notification import parse_notification
    urls = [doc['url'] for doc in parse_notification(tender.notification_raw or {}).get('documents', []) if doc.get('url')]
    previews = document_preview_map(tender, urls)
    return signature(['risk-source-input-v1', tender.notification_raw, [
        (url, preview.pk, preview.content_hash, preview.parser_version, preview.html, preview.error, preview.kind)
        for url, preview in sorted(previews.items())]])


def _save_risk_result(tender, data, document_names, *, expected_inputs=None):
    from tenders.tender_data import save_analysis_projection
    input_key = expected_inputs or _risk_input_fingerprint(tender)
    # Legacy manually seeded snapshots cannot claim independent provenance.
    if data.get('conditions_key') or data.get('notice_key'):
        data = {**data, 'risk_input_key': input_key}
    return save_analysis_projection(tender, kind='risk', input_fingerprint=input_key,
        values={'risk_assessment': data, 'risk_assessment_docs': document_names,
                'risk_checked_at': timezone.now(), 'risk_error': ''},
        basis=[{'document_name': name} for name in document_names], expected_inputs=expected_inputs)


def risk_assessment_for(tender, *, force=False):
    """Compatibility read: only common intake can populate risk facts."""
    from .national_regime import risk_projection
    from .risk_assessment import preliminary_summary
    from .notification import parse_notification
    if tender.law != "fz44":
        return None
    card = parse_notification(tender.notification_raw or {})
    if not tender.notification_raw and not tender.risk_assessment and not tender.v2_source_items.exists():
        return None
    return risk_projection(tender, tender.risk_assessment or preliminary_summary(card), card)


@transaction.atomic
def push_to_estimate(tender, user):
    """Create a calculation from the accepted working items and their source facts."""
    from decimal import Decimal as _D

    from tenders.models import TenderEstimate, TenderLine

    from .notification import parse_notification
    from .stats import price_stats_for

    tender = Tender.objects.select_for_update().get(pk=tender.pk)
    if tender.source == Tender.EAT:
        raise ValueError("Расчёт закупки ЕАТ пока недоступен: требуется отдельный разбор её спецификации.")
    existing = tender.estimates.order_by('pk').first()
    if existing:
        return existing.pk
    from tenders.tender_data import prepare_tender_for_write
    prepare_tender_for_write(tender)
    card = parse_notification(tender.notification_raw) if tender.notification_raw else None
    from tenders.calculation_v2_pipeline import active_calculation_items, ingest_source_items, build_commercial_items
    from tenders.document_enrichment import effective_item_requirements, notification_origin, notification_quote_source
    items = (card or {}).get('items', [])
    originals = items
    sources = active_calculation_items(tender)
    if not sources and items:
        sources = ingest_source_items(tender)
    working = build_commercial_items(tender=tender, sources=sources) if sources else []
    working_by_source = {}
    for product in working:
        for source in product.source_items.all():
            if source.pk in working_by_source:
                raise ValueError('Неоднозначная связь рабочей позиции; требуется проверка.')
            working_by_source[source.pk] = product.pk
    financials = {}
    if sources:
        source_group_members = {}
        for source in sources:
            if source.metadata.get('relationship') == 'component':
                origin = notification_origin(source)
                if origin:
                    source_group_members.setdefault(origin.pk, []).append(source.pk)
        items = []
        for source in sources:
            origin = notification_origin(source)
            index = (origin.metadata or {}).get('notification_index') if origin else None
            original = originals[index] if type(index) is int and 0 <= index < len(originals) else {}
            quote = notification_quote_source(source)
            requirements = effective_item_requirements(source, strict=True)
            items.append({'name': source.original_text, 'quantity': source.quantity, 'unit': source.unit,
                          'price': original.get('price') if quote else None,
                          'code': original.get('code'), 'code_name': original.get('code_name'),
                          'characteristics': requirements.get('characteristics', []),
                          'source_item_id': source.pk, 'source_requirements': requirements,
                          'source_provenance': source.provenance,
                          'group_key': f'source-{origin.pk}' if origin and source.metadata.get('relationship') == 'component' else '',
                          'group_name': str(source.metadata.get('parent_display_name') or origin.original_text)[:120] if origin and source.metadata.get('relationship') == 'component' else '',
                          'source_group': {'source_item_id': origin.pk, 'member_source_ids': source_group_members.get(origin.pk, []), 'component_quantity': str(source.quantity), 'quantity': str(original.get('quantity') or ''), 'unit': original.get('unit', ''), 'price': str(original.get('price') or ''), 'sum': str(original.get('sum') or '')} if origin and source.metadata.get('relationship') == 'component' else {},
                          'nmck_unit_unknown': quote is None or original.get('price') is None})
            if origin and quote is None:
                financials[origin.pk] = {'source_item_id': origin.pk, 'name': origin.original_text,
                                       'quantity': str(original.get('quantity') or ''), 'unit': original.get('unit', ''),
                                       'price': str(original.get('price') or ''), 'sum': str(original.get('sum') or '')}
    cust = (card or {}).get("customer", {})
    # tenders показывает "№ {tender_number} — {name}", поэтому name = только заказчик
    customer = (cust.get("short_name") or "").split(",")[0].strip() \
        or _short_org_name(cust.get("name", "")) \
        or (Organization.objects.filter(inn=tender.customer_inn).values_list("name", flat=True).first() or "") \
        or (f"ИНН {tender.customer_inn}" if tender.customer_inn else "заказчик не распознан")

    stats = price_stats_for(tender, card)
    from tenders.models import TenderSettings

    reduction = (
        _D(f"{stats['suggested_reduction']}.00") if stats
        else TenderSettings.objects.get_or_create(pk=1)[0].default_reduction_percent
    )
    if stats:
        tender.market_forecast_percent = reduction
        tender.market_forecast_sample_count = stats["count"]
        tender.market_forecast_at = timezone.now()
        tender.save(update_fields=["market_forecast_percent", "market_forecast_sample_count", "market_forecast_at"])
    from tenders.input_freshness import conditions_fingerprint
    snapshot = {"is_incomplete": True, "source_financials": list(financials.values()), "source_nmck_total": str(tender.max_price) if tender.max_price is not None else None,
                'conditions_fingerprint': conditions_fingerprint(tender.conditions)}
    if stats:
        snapshot["price_stats"] = {
            "median": stats["median"],
            "range_lo": stats["range_lo"],
            "range_hi": stats["range_hi"],
            "count": stats["count"],
            "categories": stats["categories"],
        }

    estimate = TenderEstimate.objects.create(
        owner=user,
        tender=tender,
        tender_number=tender.purchase_number[:100],
        name=customer[:300],
        reduction_percent=reduction,
        summary_snapshot=snapshot,
    )

    lines = []
    for i, item in enumerate(items):
        chars = [c for c in (item.get("characteristics") or []) if c.get("name") or c.get("value")]
        requirements = {
            "requirements": [
                {**c, "label": c.get("name") or "Характеристика", "value": c.get("value", ""), "source": "из извещения" if c.get("source", "notification") == "notification" else "из документации"}
                for c in chars
            ],
            "missing": [],
            "questions": [],
            "source_name": item.get("name", ""),
            "source_unit": item.get("unit", ""),
            **{key: item[key] for key in ('source_item_id', 'source_requirements', 'source_provenance', 'nmck_unit_unknown', 'source_group') if key in item},
        }
        code = "; ".join(c for c in [item.get("code"), item.get("code_name")] if c)
        lines.append(TenderLine(
            estimate=estimate, sort_order=i, group_key=item.get("group_key", ""), group_name=item.get("group_name", ""),
            commercial_item_id=working_by_source.get(item.get('source_item_id')),
            name=(item.get("name") or "Позиция")[:500],
            quantity=_parse_price(item.get("quantity")) or _D("0"),
            nmck_unit=_parse_price(item.get("price")) or _D("0"),
            comment=code[:500],
            requirements=requirements if chars or item.get("source_item_id") else {},
        ))
    if not lines:
        lines.append(TenderLine(
            estimate=estimate, sort_order=0, name=(tender.title or tender.object_info)[:500],
            quantity=_D("0"), nmck_unit=_parse_price(tender.max_price) or _D("0"),
            comment="Позиции не разобраны — см. файлы извещения", requirements={},
        ))
    TenderLine.objects.bulk_create(lines)

    tender.status = Tender.PUSHED
    tender.save(update_fields=["status"])
    return estimate.pk


def _short_org_name(full_name: str) -> str:
    text = " ".join((full_name or "").split())
    low = text.lower()
    for phrase, abbr in _ORG_ABBR:
        if phrase in low:
            rest = text[low.index(phrase) + len(phrase):].strip(' "«»')
            return f"{abbr} {rest}".strip() if rest else abbr
    return text


def _org_fields(source: dict, law: str) -> dict:
    """Нормализуем ответ реестра организаций (у 44 и 223 разная форма)."""
    source = source or {}
    if law == "fz223":
        main = source.get("mainInfo") or {}
        contact = source.get("contactInfo") or {}
        return {
            "name": _short_org_name(main.get("fullName", "")),
            "short_name": main.get("shortName", ""),
            "city": "",
            "region_name": (main.get("region") or "").title(),
            "address": main.get("postalAddress") or main.get("legalAddress") or "",
            "email": contact.get("contactEmail", ""),
            "website": contact.get("website", ""),
        }
    address = source.get("factualAddress") or {}
    contact = source.get("responsibleInfo") or {}
    person = contact.get("contactPersonInfo") or {}
    return {
        "name": _short_org_name(source.get("fullName", "")),
        "short_name": (source.get("shortName") or "").split(",")[0].strip(),
        "city": (address.get("city") or {}).get("fullName", ""),
        "region_name": (address.get("region") or {}).get("fullName", ""),
        "address": source.get("factAddress") or source.get("postalAddress") or "",
        "email": source.get("email", ""),
        "website": "",
    }


def enrich_one_org(inn: str, law: str) -> Organization | None:
    inn = (inn or "").strip()
    if not inn:
        return None
    try:
        source = gosplan.fetch_organization(inn, law)
    except gosplan.GosplanError:
        return None
    org, _ = Organization.objects.update_or_create(inn=inn, defaults=_org_fields(source, law))
    return org


def enrich_organizations(limit: int = 20) -> int:
    """Подтянуть карточки заказчиков по ИНН, которых ещё нет в кэше. Один запрос на ИНН."""
    known = set(Organization.objects.values_list("inn", flat=True))
    todo, seen = [], set()
    for law, inn in Tender.objects.exclude(customer_inn="").values_list("law", "customer_inn"):
        inn = (inn or "").strip()
        if inn and inn not in known and inn not in seen:
            seen.add(inn)
            todo.append((law, inn))
        if len(todo) >= limit:
            break

    saved = 0
    for index, (law, inn) in enumerate(todo):
        if index:
            time.sleep(gosplan.THROTTLE_SECONDS)
        try:
            source = gosplan.fetch_organization(inn, law)
        except gosplan.RateLimitError:
            break
        except gosplan.GosplanError:
            continue
        Organization.objects.update_or_create(inn=inn, defaults=_org_fields(source, law))
        saved += 1
    return saved


def fetch_tender_outcome(tender) -> dict:
    """Забрать факт торгов по номеру закупки через реестр контрактов ГосПлан.
    Работает по самому тендеру — не требует нашего расчёта: снижение считаем
    от официальной НМЦК (tender.max_price), той же, что использует протокол.

    Не решает само, выиграли мы или нет — это по умолчанию неизвестно без
    настроенного COMPANY_INN (свой ИНН нигде в проекте раньше не хранился).
    Если задан — сравнивает с суплаерами найденного контракта и возвращает
    auto_status; если нет — возвращает найденную цену/снижение, а решение
    «выиграли/проиграли» остаётся за администратором (см. enter_outcome).
    """
    try:
        rows = gosplan.fetch_contracts({"purchase_number": tender.purchase_number, "limit": 5})
    except gosplan.GosplanError:
        return {"found": False}
    if not rows:
        return {"found": False}
    row = rows[0]
    price = row.get("price")
    result: dict = {
        "found": True, "price": price, "suppliers": [str(s) for s in (row.get("suppliers") or [])],
        "reg_num": row.get("reg_num") or "",
        "exe_start": _parse_date(row.get("exe_start")),
        "exe_end": _parse_date(row.get("exe_end")),
    }
    if price is not None:
        result["reduction_percent"] = reduction_percent_from(tender.max_price, Decimal(str(price)))

    company_inn = os.getenv("COMPANY_INN", "").strip()
    if company_inn and price is not None:
        result["auto_status"] = Tender.OUTCOME_WON if company_inn in result["suppliers"] else Tender.OUTCOME_LOST
    return result


# «Итог опубликован» ждёт контракта с ИНН победителя: это дни, чаще проверять незачем.
CONTRACT_RECHECK = timedelta(hours=6)


def retry_pending_outcomes(*, limit: int = 5) -> tuple[int, int]:
    """Фоновая попытка забрать факт торгов для тендеров «На торгах», у которых
    итог ещё не внесён — тот же ГосПлан-запрос, что и ручная кнопка «Забрать итог
    автоматически» на странице тендера, просто без захода туда. Сама решает
    выиграли/проиграли только если настроен COMPANY_INN (см. fetch_tender_outcome) —
    иначе оставляет цену/снижение как есть, а решение по-прежнему за администратором.
    Идёт мелкими порциями по тому же паттерну, что retry_pending_documents/_risks."""
    attempted = succeeded = 0
    tenders = _secondary_working(Tender.objects.filter(
        Q(outcome_status=Tender.OUTCOME_PENDING, outcome_checked_at__isnull=True)
        | Q(outcome_status=Tender.OUTCOME_PUBLISHED, outcome_checked_at__lt=timezone.now() - CONTRACT_RECHECK)
        # Архивный показанный тендер, который мы не отслеживали (см. purge_stale) —
        # протокол уже проверяли (retry_pending_protocols), но цены в нём не
        # нашлось (не опубликован/несостоявшиеся торги) — добираем контрактом.
        | Q(status=Tender.DISMISSED, outcome_status__in=(Tender.OUTCOME_DRAFT, Tender.OUTCOME_NOT_PARTICIPATED), contract_price__isnull=True,
            protocol_checked_at__isnull=False, outcome_checked_at__isnull=True)
        | Q(status=Tender.DISMISSED, contract_price__isnull=False, contract_winner_inn="",
            outcome_checked_at__lt=timezone.now() - CONTRACT_RECHECK)
    ).filter(source=Tender.EIS)).order_by("created_at")[:50]
    for tender in tenders:
        if attempted >= limit:
            break
        attempted += 1
        try:
            outcome = fetch_tender_outcome(tender)
        except Exception:
            logger.exception("Outcome retry failed for tender %s", tender.purchase_number)
            continue
        if tender.outcome_status == Tender.OUTCOME_PUBLISHED:
            succeeded += _reconcile_published_with_contract(tender, outcome)
            continue
        if not outcome.get("found"):
            continue
        if tender.outcome_status in (Tender.OUTCOME_DRAFT, Tender.OUTCOME_NOT_PARTICIPATED):
            # Мы в этом тендере не участвовали — только факты для статистики,
            # стадию сделки (draft) не трогаем, «выигран/проигран» тут неуместны.
            tender.contract_price = outcome.get("price")
            tender.contract_reduction_percent = outcome.get("reduction_percent")
            tender.contract_reg_num = outcome.get("reg_num") or tender.contract_reg_num
            tender.contract_winner_inn = (outcome.get("suppliers") or [""])[0] or tender.contract_winner_inn
            tender.contract_exe_start = outcome.get("exe_start") or tender.contract_exe_start
            tender.contract_exe_end = outcome.get("exe_end") or tender.contract_exe_end
            tender.outcome_checked_at = timezone.now()
            tender.save(update_fields=[
                "contract_price", "contract_reduction_percent", "contract_reg_num", "contract_winner_inn",
                "contract_exe_start", "contract_exe_end", "outcome_checked_at",
            ])
            _record_contract_stat(tender)
        elif outcome.get("auto_status"):
            apply_tender_outcome(
                tender, status=outcome["auto_status"], price=outcome.get("price"),
                reduction_percent=outcome.get("reduction_percent"), source=Tender.OUTCOME_AUTO,
                reg_num=outcome.get("reg_num"), winner_inn=(outcome.get("suppliers") or [""])[0], exe_start=outcome.get("exe_start"), exe_end=outcome.get("exe_end"),
            )
        else:
            tender.contract_price = outcome.get("price")
            tender.contract_reduction_percent = outcome.get("reduction_percent")
            tender.contract_reg_num = outcome.get("reg_num") or tender.contract_reg_num
            tender.contract_winner_inn = (outcome.get("suppliers") or [""])[0] or tender.contract_winner_inn
            tender.contract_exe_start = outcome.get("exe_start") or tender.contract_exe_start
            tender.contract_exe_end = outcome.get("exe_end") or tender.contract_exe_end
            tender.outcome_checked_at = timezone.now()
            tender.save(update_fields=["contract_price", "contract_reduction_percent", "contract_reg_num", "contract_winner_inn", "contract_exe_start", "contract_exe_end", "outcome_checked_at"])
        succeeded += 1
    return attempted, succeeded


def _reconcile_published_with_contract(tender, outcome: dict) -> bool:
    """Протокол вышел, но нашу заявку не опознали — решаем по ИНН победителя в контракте.
    Цену и снижение оставляем из протокола: они уже посчитаны от НМЦК закупки."""
    if not outcome.get("auto_status"):
        tender.outcome_checked_at = timezone.now()
        tender.save(update_fields=["outcome_checked_at"])
        return False
    apply_tender_outcome(
        tender, status=outcome["auto_status"],
        price=tender.contract_price if tender.contract_price is not None else outcome.get("price"),
        reduction_percent=(
            tender.contract_reduction_percent if tender.contract_reduction_percent is not None
            else outcome.get("reduction_percent")
        ),
        reg_num=outcome.get("reg_num"), winner_inn=(outcome.get("suppliers") or [""])[0], exe_start=outcome.get("exe_start"), exe_end=outcome.get("exe_end"),
        source=Tender.OUTCOME_AUTO,
    )
    return True


def apply_tender_outcome(tender, *, status, price=None, reduction_percent=None, source, reg_num=None, winner_inn=None, exe_start=None, exe_end=None) -> None:
    """Записать факт торгов на ТЕНДЕР (не на расчёт — расчёт можно пересчитать
    или удалить, а то, что случилось с тендером, должно остаться и после
    архивации). Пишем ContractStat при любом исходе (не только победа) —
    постоянная запись для статистики, переживает и архивацию, и чистку Tender.

    «Результат» фиксирует итог торгов. Карточка остаётся на этой стадии,
    пока пользователь явно не скроет её в архив."""
    tender.outcome_status = status
    if price is not None:
        tender.contract_price = price
    if reduction_percent is not None:
        tender.contract_reduction_percent = reduction_percent
    if reg_num:
        tender.contract_reg_num = reg_num
    if winner_inn:
        tender.contract_winner_inn = winner_inn
    if exe_start:
        tender.contract_exe_start = exe_start
    if exe_end:
        tender.contract_exe_end = exe_end
    tender.outcome_checked_at = timezone.now()
    tender.outcome_source = source
    tender.save(update_fields=[
        "outcome_status", "contract_price", "contract_reduction_percent", "contract_reg_num", "contract_winner_inn",
        "contract_exe_start", "contract_exe_end", "outcome_checked_at", "outcome_source",
    ])
    _record_contract_stat(tender)


def _record_contract_stat(tender) -> None:
    """Постоянная запись для статистики прогноза — не зависит от того, жив ли
    ещё сам Tender (архив можно чистить, эта запись останется). is_ours —
    только когда контракт реально выигран нами, не факт участия.

    own_funnel=True — маркер «это наша воронка» (Входящие → Архив), а не
    отдельный скан рынка по категориям (collect_price_stats): статистика
    прогноза (price_stats_for) считает только own_funnel=True.
    Номер контракта не всегда известен (не у всех архивных тендеров дошло
    до контракта) — используем свой формат, чтобы не столкнуться с
    уникальностью (law, contract_reg_num) у настоящих номеров из рынка."""
    if tender.contract_price is None or tender.contract_reduction_percent is None:
        return
    from .stats import category_for_codes

    reg_num = tender.contract_reg_num or f"tender:{tender.purchase_number}"
    ContractStat.objects.update_or_create(
        law=tender.law, purchase_number=tender.purchase_number,
        defaults={
            "contract_reg_num": reg_num,
            "category": category_for_codes(tender.okpd2, [], effective_okpd2(FilterSettings.load())),
            "okpd2": tender.okpd2, "region": tender.region, "subject": tender.title or tender.object_info,
            "nmck": tender.max_price, "final_price": tender.contract_price,
            "discount_pct": tender.contract_reduction_percent,
            "winner_inn": tender.contract_winner_inn,
            "contract_date": (tender.outcome_checked_at or timezone.now()).date(),
            "is_ours": tender.outcome_status == Tender.OUTCOME_WON,
            "own_funnel": True, "shared_purchase": False, "nmck_checked": True,
        },
    )


def archive_stage_for(tender) -> str:
    if (tender.status == Tender.NEW and tender.restored_at) or not tender.estimates.exists():
        return "incoming" if tender.review == Tender.UNREVIEWED else "evaluation"
    if tender.status != Tender.DISMISSED and tender.outcome_status == Tender.OUTCOME_NOT_PARTICIPATED:
        return "not_participated"
    return {
        Tender.OUTCOME_DRAFT: "calculation",
        Tender.OUTCOME_NOT_PARTICIPATED: "calculation",
        Tender.OUTCOME_PENDING: "bidding",
        Tender.OUTCOME_PUBLISHED: "published",
        Tender.OUTCOME_LOST: "lost",
        Tender.OUTCOME_WON: "won",
    }[tender.outcome_status]


def archive_tender(tender) -> None:
    if tender.status == Tender.DISMISSED:
        return
    tender.archived_from_stage = archive_stage_for(tender)
    tender.status = Tender.DISMISSED
    tender.archived_at = timezone.now()
    tender.save(update_fields=["status", "archived_at", "archived_from_stage"])


def dismiss_tender(tender, *, reason=None) -> None:
    """The sole implementation behind the UI and assistant 'hide tender' action."""
    from .models import TenderDismissalFeedback

    if tender.review == Tender.UNREVIEWED and reason in dict(TenderDismissalFeedback.REASON_CHOICES):
        TenderDismissalFeedback.objects.create(tender=tender, reason=reason)
    clear_tender_document_previews(tender)
    archive_tender(tender)
    from .models import TenderHistory
    TenderHistory.objects.filter(tender_id=tender.pk).update(
        decision_source="manual", decision_at=timezone.now())


def restore_tender(tender) -> None:
    if tender.status != Tender.DISMISSED:
        raise ValueError("Скрытый тендер не найден")
    stage = tender.archived_from_stage or archive_stage_for(tender)
    outcomes = {
        "calculation": Tender.OUTCOME_DRAFT,
        "bidding": Tender.OUTCOME_PENDING,
        "published": Tender.OUTCOME_PUBLISHED,
        "lost": Tender.OUTCOME_LOST,
        "won": Tender.OUTCOME_WON,
        "not_participated": Tender.OUTCOME_NOT_PARTICIPATED,
    }
    fields = ["status", "archived_at", "archived_from_stage", "restored_at"]
    if stage in ("incoming", "evaluation"):
        tender.status = Tender.NEW
        if stage == "incoming":
            tender.review = Tender.UNREVIEWED
        elif tender.review == Tender.UNREVIEWED:
            tender.review = Tender.INTERESTING
        fields.append("review")
    elif stage in outcomes and tender.estimates.exists():
        tender.status = Tender.PUSHED
        tender.outcome_status = outcomes[stage]
        fields.append("outcome_status")
    else:
        raise ValueError("Невозможно восстановить тендер на исходном этапе. Проверьте этап архива и привязку расчёта.")
    tender.archived_at = None
    tender.archived_from_stage = ""
    tender.restored_at = timezone.now()
    tender.save(update_fields=fields)
    from .models import TenderHistory
    TenderHistory.objects.filter(tender_id=tender.pk).update(filtered_out=False, reason_code="",
        reason_text="", decision_source="manual", decision_at=timezone.now())
    from .intake import decide
    decide(tender.pk, existing=True)


def set_tender_review(tender, review) -> None:
    if review not in dict(Tender.REVIEW_CHOICES):
        raise ValueError("Недопустимый статус проверки")
    tender.review = review
    tender.save(update_fields=["review"])


def update_filter_words(*, include_words, exclude_words):
    if not isinstance(include_words, str) or not isinstance(exclude_words, str):
        raise ValueError("Нужны текстовые плюс- и минус-слова")
    return save_selection_settings({"include_words": include_words, "exclude_words": exclude_words})


def toggle_forecast_inclusion(tender):
    if tender.status != Tender.DISMISSED:
        raise ValueError("Скрытый тендер не найден")
    stat = ContractStat.objects.filter(law=tender.law, purchase_number=tender.purchase_number, own_funnel=True).first()
    if stat is None:
        raise ValueError("Результат торгов ещё не попал в статистику прогноза")
    stat.forecast_included = not stat.forecast_included
    stat.save(update_fields=["forecast_included"])
    return stat


PROTOCOL_RECHECK = timedelta(minutes=30)
# Уже завершённые (итог внесён вручную) — дозаполняем протоколом для статистики, но не чаще раза в сутки.
PROTOCOL_BACKFILL_RECHECK = timedelta(days=1)
PROTOCOL_PAUSE_SECONDS = 20


def reduction_percent_from(nmck, price):
    try:
        return ((Decimal(str(nmck)) - price) / Decimal(str(nmck)) * 100).quantize(Decimal("0.01"))
    except (InvalidOperation, ZeroDivisionError, TypeError):
        return None


def _decide_status_from_protocol(tender) -> None:
    """Опознали свою заявку — «Выигран»/«Проигран», нет — «Итог опубликован».
    Решения, принятые вручную, и «Не участвовали» не трогаем."""
    from . import protocols

    decidable = tender.outcome_status in (Tender.OUTCOME_PENDING, Tender.OUTCOME_PUBLISHED) or (
        tender.outcome_status in (Tender.OUTCOME_WON, Tender.OUTCOME_LOST)
        and tender.outcome_source == Tender.OUTCOME_AUTO
    )
    if not decidable or not tender.protocol:
        return
    ours = protocols.find_ours(tender.protocol, bid_number=tender.bid_number, bid_price=tender.bid_price)
    if ours:
        status = Tender.OUTCOME_WON if ours.get("rank") == 1 and not ours.get("rejected") else Tender.OUTCOME_LOST
    else:
        status = Tender.OUTCOME_PUBLISHED
    apply_tender_outcome(
        tender, status=status, price=tender.contract_price,
        reduction_percent=tender.contract_reduction_percent, source=Tender.OUTCOME_AUTO,
    )


def check_protocol(tender) -> bool:
    """Забрать итоговый протокол из ЕИС и применить к тендеру. False — протокола ещё нет.
    Работает по любому тендеру — не требует нашего расчёта (архивные показанные
    тендеры проверяются точно так же, для статистики). ProtocolError (сеть/ЕИС)
    пробрасывается: вызывающий решает, продолжать ли."""
    from . import protocols

    tender.protocol_checked_at = timezone.now()
    protocol = protocols.fetch_protocol(tender.eis_url or "")
    if not protocol:
        tender.save(update_fields=["protocol_checked_at"])
        return False
    tender.protocol = protocol
    update_fields = ["protocol", "protocol_checked_at"]
    win = protocols.winner(protocol)
    if win and win.get("price"):
        price = Decimal(win["price"])
        nmck = protocol.get("nmck") or tender.max_price
        tender.contract_price = price
        tender.contract_reduction_percent = reduction_percent_from(nmck, price)
        update_fields += ["contract_price", "contract_reduction_percent"]
    tender.save(update_fields=update_fields)
    if tender.outcome_status not in (Tender.OUTCOME_DRAFT, Tender.OUTCOME_NOT_PARTICIPATED):
        _decide_status_from_protocol(tender)
    elif tender.contract_price is not None:
        # Архивный тендер без нашего расчёта — протокол всё равно накопил цену/
        # снижение для статистики, только записываем её отдельно от исхода.
        _record_contract_stat(tender)
    return True


@transaction.atomic
def set_our_bid(estimate, *, bid_number: str, bid_price) -> None:
    from tenders.tender_data import prepare_tender_for_write
    tender = prepare_tender_for_write(estimate.tender)
    estimate.tender = tender
    tender.bid_number = (bid_number or "").strip()[:40]
    tender.bid_price = bid_price
    tender.selected_estimate = estimate
    tender.save(update_fields=["bid_number", "bid_price", "selected_estimate"])
    _decide_status_from_protocol(tender)


def retry_pending_protocols(*, limit: int = 6, pause: float = PROTOCOL_PAUSE_SECONDS) -> tuple[int, int]:
    """Фоновая проверка протоколов — три источника, приоритет в этом порядке:
    «Торги» после дедлайна (самое срочное), уже решённые в пайплайне без
    протокола (для статистики снижения раз в сутки), и архивные показанные
    тендеры без нашего расчёта вообще (см. purge_stale — тоже для статистики,
    самый низкий приоритет, добирает то, что осталось от бюджета). На первом
    же сбое ЕИС останавливаемся до следующего тика — частые запросы с одного
    IP ЕИС наказывает сбросом соединений для всего сервера."""
    from .protocols import ProtocolError

    now = timezone.now()
    base = _secondary_working(Tender.objects.filter(protocol={}, law="fz44", source=Tender.EIS))
    bidding = base.filter(
        Q(protocol_checked_at__isnull=True) | Q(protocol_checked_at__lt=now - PROTOCOL_RECHECK),
        outcome_status=Tender.OUTCOME_PENDING, collecting_finished_at__lt=now,
    ).order_by("collecting_finished_at")
    finished = base.filter(
        Q(protocol_checked_at__isnull=True) | Q(protocol_checked_at__lt=now - PROTOCOL_BACKFILL_RECHECK),
        outcome_status__in=(Tender.OUTCOME_WON, Tender.OUTCOME_LOST, Tender.OUTCOME_NOT_PARTICIPATED),
    ).order_by("-last_pulled_at")
    archived_untouched = base.filter(
        status=Tender.DISMISSED,
    ).filter(
        Q(protocol_checked_at__isnull=True) | Q(protocol_checked_at__lt=now - PROTOCOL_BACKFILL_RECHECK),
        Q(collecting_finished_at__lt=now) | Q(collecting_finished_at__isnull=True),
    ).order_by("-archived_at")
    tenders = (list(bidding[:limit]) + list(finished[:limit]) + list(archived_untouched[:limit]))[:limit]

    attempted = succeeded = 0
    for tender in tenders:
        if attempted:
            time.sleep(pause)
        attempted += 1
        try:
            succeeded += check_protocol(tender)
        except ProtocolError as exc:
            logger.warning("protocols: ЕИС не ответил по %s (%s) — продолжим в следующий тик", tender.purchase_number, exc)
            break
    return attempted, succeeded

@transaction.atomic
def save_selection_settings(payload):
    """Update tender discovery settings from UI or assistant with one contract."""
    if not isinstance(payload, dict):
        raise ValueError("Настройки должны быть объектом")
    settings = FilterSettings.load()
    if "include_words" in payload:
        settings.include_words = str(payload["include_words"]).strip()
    if "exclude_words" in payload:
        settings.exclude_words = str(payload["exclude_words"]).strip()
    if "profile_triage_enabled" in payload:
        value = payload["profile_triage_enabled"]
        if not isinstance(value, bool):
            raise ValueError("Режим автоматического отбора должен быть логическим значением")
        settings.profile_triage_enabled = value
    if "min_price" in payload:
        try:
            price = Decimal(str(payload["min_price"]))
            if not price.is_finite() or price < 0 or price >= Decimal("100000000000000"):
                raise ValueError
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("Минимальная цена должна быть неотрицательным числом")
        settings.min_price = price
    if "window_days" in payload:
        try:
            days = int(payload["window_days"])
        except (ValueError, TypeError):
            raise ValueError("Неверный период поиска")
        if not 1 <= days <= 365:
            raise ValueError("Период поиска должен быть от 1 до 365 дней")
        settings.window_days = days
    if "okpd2_codes" in payload:
        codes = payload["okpd2_codes"]
        if not isinstance(codes, list) or not all(isinstance(x, str) for x in codes):
            raise ValueError("Неверный список кодов ОКПД2")
        import re
        if any(not re.fullmatch(r"[0-9.\-]{2,50}", c) for c in codes):
            raise ValueError("Неверный код ОКПД2")
        settings.okpd2_codes = list(dict.fromkeys(codes))
    if "regions" in payload:
        regions = payload["regions"]
        if not isinstance(regions, list) or not all(str(x).isdigit() and 1 <= int(x) <= 99 for x in regions):
            raise ValueError("Неверный список регионов")
        settings.regions = [str(x) for x in regions]
    if "sources" in payload:
        sources = payload["sources"]
        if not isinstance(sources, list) or not sources or any(x not in (Tender.EIS, Tender.EAT) for x in sources):
            raise ValueError("Выберите ЕИС, ЕАТ или оба источника")
        settings.sources = list(dict.fromkeys(sources))
    if "laws" in payload:
        laws = payload["laws"]
        if not isinstance(laws, list) or not laws or any(x not in ("fz44", "fz223") for x in laws):
            raise ValueError("Необходимо выбрать 44-ФЗ, 223-ФЗ или оба закона")
        settings.laws = laws
    from .primary_search import validate_primary, word_pattern
    if "primary_filters" in payload:
        if not isinstance(payload["primary_filters"], dict):
            raise ValueError("Первичные фильтры должны быть объектом")
        settings.primary_filters = validate_primary({**settings.primary_filters, **payload["primary_filters"]})
    if "include_words" in payload:
        word_pattern(settings.include_words)
    maximum = settings.primary_filters.get("max_price_le")
    if maximum is not None and Decimal(maximum) < settings.min_price:
        raise ValueError("Максимальная цена должна быть не меньше минимальной")
    from .primary_search import build_primary_params, split_primary_requests
    for law in effective_laws(settings):
        split_primary_requests(build_primary_params(settings, law, timezone.now()), settings.include_words, law)
    settings.save()
    return {"updated": True, "primary_filters": settings.primary_filters, "min_price": str(settings.min_price),
            "window_days": settings.window_days, "laws": settings.laws}


def evaluation_settings_form(payload):
    values, errors = {}, []
    for name, label, kind, low, high in EVALUATION_NUMBERS:
        raw = str(payload.get(name, "")).strip().replace(",", ".")
        try:
            value = kind(raw)
        except (ValueError, InvalidOperation):
            errors.append(f"{label}: нужно число.")
            continue
        if not low <= value <= high:
            errors.append(f"{label}: допустимо от {low} до {high}.")
        values[name] = value
    from .risk_policy import DEFAULT_FACTOR_LEVELS, RISK_THRESHOLD_FIELDS, THRESHOLD_PAIRS, risk_thresholds
    current = FilterSettings.objects.filter(pk=1).values_list("risk_factor_levels", flat=True).first() or {}
    levels = dict(current)
    thresholds = risk_thresholds(current)
    for key, label, default, lo, hi in RISK_THRESHOLD_FIELDS:
        raw = str(payload.get("risk_" + key, thresholds[key])).strip()
        try:
            value = int(raw)
        except (ValueError, TypeError):
            errors.append(f"{label}: нужно целое число.")
            continue
        if not lo <= value <= hi:
            errors.append(f"{label}: допустимо от {lo} до {hi}.")
        else:
            thresholds[key] = value
    for lo, hi in THRESHOLD_PAIRS:
        if thresholds[lo] >= thresholds[hi]:
            errors.append("Нижний порог должен быть меньше верхнего.")
    levels["_thresholds"] = thresholds
    for key, label in RISK_FACTOR_LABELS:
        level = payload.get(f"level_{key}", current.get(key, DEFAULT_FACTOR_LEVELS[key]))
        if level not in dict(RISK_LEVEL_CHOICES):
            errors.append(f"{label}: выберите уровень риска.")
        levels[key] = level
    values["risk_factor_levels"] = levels
    if errors:
        return values, errors
    if values["risk_critical_days"] >= values["risk_warning_days"]:
        errors.append("Критический срок должен быть меньше короткого.")
    if values["roi_thin_percent"] >= values["roi_good_percent"]:
        errors.append("Граница жёлтой зоны ROI должна быть ниже зелёной.")
    if values["stats_min_samples"] > values["stats_target_count"]:
        errors.append("Минимум закупок для прогноза не может быть больше их целевого числа.")
    if values["reduction_hint_min"] >= values["reduction_hint_max"]:
        errors.append("Нижняя граница подсказки снижения должна быть меньше верхней.")
    return values, errors


@transaction.atomic
def save_evaluation_settings(payload):
    """One validation and save path for the settings page and the assistant."""
    from tenders.models import TenderSettings

    if not isinstance(payload, dict):
        raise ValueError("Настройки оценки должны быть объектом")
    values, errors = evaluation_settings_form(payload)
    if errors:
        raise ValueError(" ".join(errors))
    filters = FilterSettings.load()
    tender_settings = TenderSettings.objects.get_or_create(pk=1)[0]
    for name, value in values.items():
        setattr(tender_settings if name in _TENDER_SETTINGS_FIELDS else filters, name, value)
    filters.save()
    tender_settings.save()
    return {"updated": True}


def _require_tender_admin(user):
    if not user.is_superuser:
        raise ValueError("Недостаточно прав для изменения тендера")


def hide_tender(user, tender_id, *, reason=None):
    _require_tender_admin(user)
    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None:
        raise ValueError("Тендер не найден")
    dismiss_tender(tender, reason=reason)
    return {"tender_id": tender.pk, "status": tender.status}


@transaction.atomic
def restore_hidden_tender(user, tender_id, keep_on_board_hours=0):
    _require_tender_admin(user)
    if type(keep_on_board_hours) is not int or not 0 <= keep_on_board_hours <= 168:
        raise ValueError("Срок закрепления должен быть от 0 до 168 часов")
    tender = Tender.objects.select_for_update().filter(pk=tender_id).first()
    if tender is None or (tender.status != Tender.DISMISSED and not keep_on_board_hours):
        raise ValueError("Скрытый тендер не найден")
    was_archived = tender.status == Tender.DISMISSED
    if was_archived:
        restore_tender(tender)
    if keep_on_board_hours:
        tender.kanban_visible_until = timezone.now() + timedelta(hours=keep_on_board_hours)
        if not was_archived and tender.status == Tender.NEW:
            tender.review = Tender.INTERESTING
        tender.save(update_fields=["kanban_visible_until", "review"])
        from django.contrib.admin.models import LogEntry, CHANGE
        LogEntry.objects.log_actions(user_id=user.pk, queryset=Tender.objects.filter(pk=tender.pk), action_flag=CHANGE,
            change_message=[{"changed": {"fields": ["Показывать на доске до"], "name": "Временное закрепление", "object": tender.kanban_visible_until.isoformat()}}])
    return {"tender_id": tender.pk, "status": tender.status}


def update_tender_review(user, tender_id, review):
    _require_tender_admin(user)
    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None:
        raise ValueError("Тендер не найден")
    set_tender_review(tender, review)
    return {"tender_id": tender.pk, "review": tender.review}


def change_forecast_inclusion(user, tender_id):
    _require_tender_admin(user)
    tender = Tender.objects.filter(pk=tender_id, status=Tender.DISMISSED).first()
    if tender is None:
        raise ValueError("Скрытый тендер не найден")
    stat = toggle_forecast_inclusion(tender)
    return {"tender_id": tender.pk, "forecast_included": stat.forecast_included}


def create_tender_estimate(user, tender_id):
    _require_tender_admin(user)
    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None:
        raise ValueError("Тендер не найден")
    if tender.estimates.exists():
        return {"tender_id": tender.pk, "estimate_id": tender.estimates.order_by("pk").first().pk, "created": False}
    estimate_id = push_to_estimate(tender, user)
    return {"tender_id": tender.pk, "estimate_id": estimate_id, "created": True}


def save_tender_bid(user, estimate_id, *, bid_number="", bid_price=None):
    _require_tender_admin(user)
    from tenders.models import TenderEstimate

    estimate = TenderEstimate.objects.filter(pk=estimate_id).select_related("tender").first()
    if estimate is None:
        raise ValueError("Расчёт тендера не найден")
    if bid_price not in (None, ""):
        try:
            bid_price = Decimal(str(bid_price).replace(" ", "").replace("\u00a0", "").replace(",", "."))
            if bid_price <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("Сумма заявки должна быть положительным числом")
    else:
        bid_price = None
    set_our_bid(estimate, bid_number=bid_number, bid_price=bid_price)
    return {"tender_id": estimate.tender_id, "bid_number": estimate.tender.bid_number, "bid_price": str(estimate.tender.bid_price) if estimate.tender.bid_price is not None else None}


def record_tender_outcome(user, estimate_id, *, status=None, actual_reduction_percent=None):
    _require_tender_admin(user)
    from .protocols import ProtocolError
    from tenders.models import TenderEstimate

    estimate = TenderEstimate.objects.filter(pk=estimate_id).select_related("tender").first()
    if estimate is None:
        raise ValueError("Расчёт тендера не найден")
    tender = estimate.tender
    try:
        reduction_percent = Decimal(str(actual_reduction_percent).replace(",", ".")) if actual_reduction_percent not in (None, "") else None
        if reduction_percent is not None and not Decimal("0") <= reduction_percent <= Decimal("100"):
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Фактическое снижение должно быть числом от 0 до 100")
    if status in (Tender.OUTCOME_WON, Tender.OUTCOME_LOST, Tender.OUTCOME_NOT_PARTICIPATED):
        price = ((tender.max_price * (1 - reduction_percent / 100)).quantize(Decimal("0.01"))
                 if reduction_percent is not None and tender.max_price is not None else None)
        apply_tender_outcome(tender, status=status, price=price, reduction_percent=reduction_percent, source=Tender.OUTCOME_MANUAL)
        return {"tender_id": tender.pk, "lifecycle_changed": True, "outcome_status": tender.outcome_status, "mode": "manual"}
    try:
        if check_protocol(tender):
            tender.refresh_from_db()
            return {"tender_id": tender.pk, "lifecycle_changed": True, "outcome_status": tender.outcome_status, "mode": "protocol"}
    except ProtocolError as exc:
        return {"tender_id": tender.pk, "lifecycle_changed": False, "warning": f"ЕИС сейчас не ответил ({exc})"}
    outcome = fetch_tender_outcome(tender)
    if not outcome.get("found"):
        return {"tender_id": tender.pk, "lifecycle_changed": False, "warning": "Контракт по этому номеру закупки пока не найден"}
    if outcome.get("auto_status"):
        apply_tender_outcome(
            tender, status=outcome["auto_status"], price=outcome.get("price"),
            reduction_percent=outcome.get("reduction_percent"), source=Tender.OUTCOME_AUTO,
            reg_num=outcome.get("reg_num"), exe_start=outcome.get("exe_start"), exe_end=outcome.get("exe_end"),
        )
        tender.refresh_from_db()
        return {"tender_id": tender.pk, "lifecycle_changed": True, "outcome_status": tender.outcome_status, "mode": "automatic"}
    tender.contract_price = outcome.get("price")
    tender.contract_reduction_percent = outcome.get("reduction_percent")
    tender.outcome_checked_at = timezone.now()
    tender.save(update_fields=["contract_price", "contract_reduction_percent", "outcome_checked_at"])
    return {"tender_id": tender.pk, "lifecycle_changed": False, "warning": "Цена контракта найдена, но итог требует ручного решения"}


def run_filter_word_audit(user):
    _require_tender_admin(user)
    from . import word_audit

    audit = word_audit.run_audit(user)
    return {"audit_id": audit.pk, "spend_rub": str(audit.spend_rub) if audit.spend_rub is not None else None}


def apply_filter_word_audit(user, chosen):
    _require_tender_admin(user)
    from . import word_audit

    if not isinstance(chosen, dict):
        raise ValueError("Нужен набор выбранных слов")
    values = {
        kind: [str(word).strip() for word in chosen.get(kind, []) if str(word).strip()]
        for kind in word_audit.SUGGESTION_KINDS
    }
    if any(key not in word_audit.SUGGESTION_KINDS for key in chosen) or not any(values.values()):
        raise ValueError("Не выбраны изменения фильтра")
    word_audit.apply_words(**values)
    return {"applied": {kind: len(words) for kind, words in values.items()}}


def run_profile_triage(user):
    _require_tender_admin(user)
    settings = FilterSettings.load()
    if not settings.profile_triage_enabled:
        raise ValueError("Сначала включите проверку профиля в настройках отбора")
    from .profile_triage import start_profile_triage_in_background

    candidates = Tender.objects.filter(status=Tender.NEW, review=Tender.UNREVIEWED)
    ids = []
    for tender in candidates.order_by("pk"):
        ids.append(tender.pk)
        if len(ids) == 100:
            break
    start_profile_triage_in_background(ids)
    return {"tender_ids": ids, "started": len(ids)}


def pull_tenders_now(user):
    _require_tender_admin(user)
    from .eis_intake_rules import direct_mode
    if direct_mode():
        from .models import EisIntakeSettings
        from .manual_collection import manual_environment,start
        if manual_environment():
            try:
                started=start()
                return {"ok":True,"started":started,"background":True,"requests_made":0,"records_received":0,"created_count":0,"duration_seconds":0,"error":""}
            except (ValueError,OSError) as exc:
                return {"ok":False,"requests_made":0,"records_received":0,"created_count":0,"duration_seconds":0,
                        "error":str(exc) if isinstance(exc,ValueError) else "Не удалось запустить разовый обход."}
        cfg = EisIntakeSettings.load()
        return {"ok": False, "requests_made": 0, "records_received": 0, "created_count": 0, "duration_seconds": 0,
                "error": "ЕИС работает автоматически." if cfg.enabled else "Сбор ЕИС выключен — ожидает разрешения."}
    from .eat_service import start_eat_pull
    # EAT takes two asynchronous API steps and must not block the existing HTTP request.
    eat_status = start_eat_pull()
    if os.getenv("GOSPLAN_API_DISABLED") == "1":
        return {"ok": False, "requests_made": 0, "records_received": 0, "created_count": 0,
                "duration_seconds": 0, "error": "Поиск ГосПлана отключён на этом сервере.",
                "eat_status": eat_status}
    if os.getenv("TENDER_DISCOVERY_ROLE") != "mirror":
        from .discovery_feed import start_discovery_pull
        started = start_discovery_pull()
        return {"ok": True, "started": started, "background": True, "requests_made": 0, "records_received": 0,
                "created_count": 0, "duration_seconds": 0, "error": "", "eat_status": eat_status}
    run = run_pull()
    return {"ok": run.ok, "requests_made": run.requests_made, "records_received": run.records_received,
            "created_count": run.created_count, "duration_seconds": run.duration_seconds, "error": run.error,
            "eat_status": eat_status}

@transaction.atomic
def answer_tender_owner_question(user, tender_id, interaction_id, answer):
    """Resolve a tender owner question and preserve its evidence event."""
    from tenders.models import OwnerFeedbackEvent, OwnerInteraction

    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None or not tender_viewable_by(user, tender):
        raise ValueError("Тендер недоступен")
    answer = str(answer).strip()
    if not answer:
        raise ValueError("Введите ответ, чтобы закрыть вопрос")
    interaction = OwnerInteraction.objects.select_for_update().filter(
        pk=interaction_id, tender_id=tender_id,
    ).first()
    if interaction is None:
        raise ValueError("Вопрос не найден или уже закрыт")
    optional_route_choice = bool(interaction.context.get("optional_route_choice")) and bool(interaction.compute_line_id)
    latest = OwnerFeedbackEvent.objects.filter(interaction=interaction).order_by("-pk").first()
    if interaction.status == "resolved" and latest and latest.raw_text == answer:
        return {"tender_id": tender_id, "interaction_id": interaction_id, "status": "resolved", "changed": False}
    if interaction.status != "open" and not (optional_route_choice and interaction.status in {"suggested", "resolved"}):
        raise ValueError("Вопрос уже закрыт; сохранённый ответ не изменён")
    options = interaction.possible_answers.get("options", []) if isinstance(interaction.possible_answers, dict) else []
    if interaction.compute_line_id and not optional_route_choice and options and answer not in options:
        raise ValueError("Выберите один из предложенных вариантов")
    OwnerFeedbackEvent.objects.create(
        interaction=interaction, actor=user, raw_text=answer,
        payload={"answer": answer}, scope="current_tender",
    )
    interaction.status = "resolved"
    interaction.answered_at = timezone.now()
    interaction.save(update_fields=["status", "answered_at"])
    if user.is_superuser and interaction.compute_line_id:
        transaction.on_commit(lambda: refresh_document_analysis(user, tender_id, routes_only=True))
    return {"tender_id": tender_id, "interaction_id": interaction_id, "status": "resolved", "changed": True}


def _ensure_document_review_ready(tender):
    """Do not apply preliminary changes while intake is running or incomplete."""
    from tenders.analysis_presentation import resolve_tender_analysis_status
    status = resolve_tender_analysis_status(tender)
    if status.processing:
        raise ValueError("Сверка ТЗ ещё выполняется; дождитесь её завершения")


@transaction.atomic
def decide_document_proposals(user, tender_id, parent_id, decision, *, schedule_routes=True):
    """Apply the complete document-composition decision used by the tender card."""
    _require_tender_admin(user)
    from tenders.models import TenderSourceItem

    _ensure_document_review_ready(Tender.objects.get(pk=tender_id))
    if decision not in {"accept", "reject"}:
        raise ValueError("Нужно выбрать: принять или отклонить предложения")
    tender = Tender.objects.select_for_update().get(pk=tender_id)
    from tenders.tender_data import prepare_tender_for_write
    prepare_tender_for_write(tender)
    parent = TenderSourceItem.objects.select_for_update().filter(pk=parent_id, tender_id=tender_id).first()
    if parent is None:
        raise ValueError("Исходная позиция тендера не найдена")
    proposals = list(TenderSourceItem.objects.filter(
        tender_id=tender_id, parent=parent, source_type="document_proposal",
    ))
    from tenders.document_enrichment import reviewable_document_proposals
    proposals = reviewable_document_proposals(proposals)
    if not proposals:
        raise ValueError("Предложения из документации не найдены")
    from tenders.models import TenderComputeJob
    verified_job = TenderComputeJob.objects.filter(tender_id=tender_id).order_by('-pk').first()
    if not (verified_job and verified_job.diagnostics.get('document_input_fingerprint') == _document_input_fingerprint(parent.tender)):
        verified_job = None
    from tenders.models import TenderCommercialItem, CalculationComponent
    affected_sources = {parent.pk, *(item.pk for item in proposals)}
    for proposal in proposals:
        affected_sources.update(proposal.metadata.get('replaces_source_ids', []))
    affected_goods = list(TenderCommercialItem.objects.filter(
        tender_id=tender_id, source_items__pk__in=affected_sources).values_list('pk', flat=True).distinct())
    reviewed_at = timezone.now().isoformat()
    for proposal in proposals:
        proposal.metadata = {**proposal.metadata, 'review_history': [*proposal.metadata.get('review_history', []),
            {'decision': decision, 'actor_id': user.pk, 'at': reviewed_at,
             'analysis_job_id': proposal.metadata.get('analysis_job_id')}]}
    if decision == "accept":
        from tenders.document_enrichment import component_total_quantity, effective_item_requirements, is_item_enrichment
        if len(proposals) > 1 and any(is_item_enrichment(item) for item in proposals):
            raise ValueError("Уточнение одного товара должно быть объединено в одно предложение; обновите анализ")
        replacement_ids = (proposals[0].metadata or {}).get("replaces_source_ids", [])
        if any((proposal.metadata or {}).get("replaces_source_ids", []) != replacement_ids for proposal in proposals):
            raise ValueError("Предложения относятся к разным версиям состава")
        if replacement_ids:
            actual_ids = set(TenderSourceItem.objects.select_for_update().filter(tender_id=tender_id, parent=parent, is_active=True, metadata__relationship="component").values_list("pk", flat=True))
            if parent.is_active or set(replacement_ids) != actual_ids:
                raise ValueError("Прежний состав изменился; обновите предложения")
        elif not parent.is_active:
            raise ValueError("Исходная позиция уже изменилась; обновите предложения")
        for proposal in proposals:
            if proposal.metadata.get("relationship") == "component":
                total = component_total_quantity(parent.quantity, proposal.metadata.get("quantity_per_parent"))
                if total is None:
                    raise ValueError("Для принятия состава нужно уточнить количество исходной позиции и компонентов")
                proposal.quantity = total
        for proposal in proposals:
            if is_item_enrichment(proposal):
                proposal.requirements = effective_item_requirements(proposal, strict=True)
            proposal.source_type = "document_extraction"
            proposal.is_active = True
            proposal.save(update_fields=["source_type", "is_active", "quantity", "requirements", "metadata"])
        if replacement_ids:
            TenderSourceItem.objects.filter(pk__in=replacement_ids, tender_id=tender_id).update(is_active=False)
        parent.is_active = False
        parent.save(update_fields=["is_active"])
        from tenders.calculation_v2_pipeline import build_commercial_items
        accepted = build_commercial_items(tender=parent.tender, sources=proposals)
        retired = TenderCommercialItem.objects.filter(pk__in=affected_goods).exclude(pk__in=[item.pk for item in accepted])
        CalculationComponent.objects.filter(commercial_item__in=retired).update(status='superseded')
        retired.update(status='superseded')
        from tenders.tender_data import mark_tender_inputs_changed
        # build_commercial_items invalidates routes only for changed working goods.
        # Promotion alone must not invalidate a route already built for this source.
        mark_tender_inputs_changed(tender)
    else:
        # Proposed routes may already reference these sources. Retain their evidence.
        for proposal in proposals:
            proposal.source_type, proposal.is_active = 'document_rejected', False
        TenderSourceItem.objects.bulk_update(proposals, ['source_type', 'is_active', 'metadata'])
        drafts = TenderCommercialItem.objects.filter(tender_id=tender_id, source_items__in=proposals, provenance__draft=True)
        CalculationComponent.objects.filter(commercial_item__in=drafts).update(status='rejected')
        drafts.update(status='rejected')
    if verified_job:
        # Promoting this job's reviewed facts changes row ids, not the analysed evidence.
        verified_job.diagnostics['document_input_fingerprint'] = _document_input_fingerprint(parent.tender)
        verified_job.save(update_fields=['diagnostics', 'updated_at'])
    if decision == "accept" and schedule_routes:
        transaction.on_commit(lambda: refresh_document_analysis(user, tender_id, routes_only=True))
    return {"tender_id": tender_id, "decision": decision, "changed": len(proposals)}


def tender_document_pdf(user, tender_id, document_index):
    """Render the authorized original attachment, without retaining its source."""
    import hashlib
    from django.core.cache import cache
    from .office import convert_office

    tender, url, name = _tender_document(user, tender_id, document_index)
    data = _fetch_doc_bytes(tender, url, name)
    if data.startswith(b"%PDF"):
        return data
    key = "office-pdf-v2:" + hashlib.sha256(data).hexdigest()
    result = cache.get(key)
    if result is None:
        result = convert_office(data, name, "pdf")
        cache.set(key, result, 3600)
    return result


@transaction.atomic
def refresh_document_analysis(user, tender_id, *, routes_only=False):
    """Schedule the shared complete intake refresh; do not create an estimate."""
    from tenders.model_call_policy import require_model_calls_allowed
    require_model_calls_allowed()
    import threading
    from tenders.models import TenderComputeJob

    _require_tender_admin(user)
    tender = Tender.objects.select_for_update().get(pk=tender_id)
    if tender.source == Tender.EAT:
        raise ValueError("Разбор документов ЕАТ ещё не подключён; используйте ссылку на исходную сессию.")
    from tenders.tender_data import prepare_tender_for_write
    prepare_tender_for_write(tender)
    active = TenderComputeJob.objects.select_for_update().filter(tender=tender, status__in=["preparing_input", "running", "queued", "routing", "preparing"]).first()
    from tenders.intake_worker import save_interrupted_job
    if active and save_interrupted_job(active):
        active = None
    if active:
        if routes_only:
            active.diagnostics["reroute_requested_by"] = user.pk
            active.save(update_fields=["diagnostics", "updated_at"])
        return {"started": False, "job_id": active.pk, "message": "Обновление уже выполняется"}
    from django.conf import settings
    diagnostics = {"intake_refresh": True, "routes_only": routes_only, "requested_by": user.pk, "refresh": {"stage": "queued", "label": "Обновление в очереди…"}}
    if routes_only:
        fingerprint = _document_input_fingerprint(tender)
        previous = TenderComputeJob.objects.filter(tender=tender, diagnostics__document_input_fingerprint=fingerprint).order_by('-pk').first()
        if previous:
            document_stages = {
                'notification', 'documents', 'source_reading', 'source_binding',
                'structure', 'national_regime', 'tz',
            }
            diagnostics['document_input_fingerprint'] = fingerprint
            diagnostics['stages'] = {name: {'state': stage.get('state'), 'outcome': stage.get('outcome'), 'result': stage.get('result'),
                'reused_from': previous.pk, 'cost_rub': '0'} for name, stage in previous.diagnostics.get('stages', {}).items()
                if name in document_stages}
            diagnostics['analysis_gaps'] = [
                gap for gap in previous.diagnostics.get('analysis_gaps', [])
                if gap.get('stage') in document_stages
            ]
            for key in ('enrichment_state', 'structure_requires_review'):
                if key in previous.diagnostics:
                    diagnostics[key] = previous.diagnostics[key]
    job = TenderComputeJob.objects.create(tender=tender, version="v2-intake-refresh", trigger="manual_document_refresh", status="queued" if settings.CALCULATION_V2_ENABLED else "preparing_input", diagnostics=diagnostics)
    if not settings.CALCULATION_V2_ENABLED:
        transaction.on_commit(lambda: threading.Thread(target=_run_document_analysis, args=(job.pk,), daemon=True).start())
    return {"started": True, "job_id": job.pk, "message": "Обновление запущено."}


def _refresh_phase(job, phase, label, *, status="preparing_input"):
    pending = type(job).objects.filter(pk=job.pk).values_list("diagnostics", flat=True).first() or {}
    if pending.get("reroute_requested_by"):
        job.diagnostics["reroute_requested_by"] = pending["reroute_requested_by"]
    job.status = status
    job.diagnostics.setdefault("stages", {})[phase] = {"state": "running", "started_at": timezone.now().isoformat()}
    job.diagnostics["refresh"] = {**job.diagnostics.get("refresh", {}), "stage": phase, "label": label, "stage_started_at": timezone.now().isoformat()}
    job.save(update_fields=["status", "diagnostics", "updated_at"])


def _document_input_fingerprint(tender):
    from tenders.calculation_v2_pipeline import _fingerprint, active_calculation_items
    from tenders.document_enrichment import effective_item_requirements
    from .notification import parse_notification
    from tenders.tender_data import document_preview_map
    urls = [item["url"] for item in parse_notification(tender.notification_raw or {}).get("documents", []) if item.get("url")]
    return _fingerprint({"notification": tender.notification_raw,
        "items": [{"id": item.pk, "name": item.original_text, "quantity": str(item.quantity), "unit": item.unit, "requirements": effective_item_requirements(item)} for item in active_calculation_items(tender)],
        "documents": [{'url': url, 'preview_id': preview.pk, 'content_hash': preview.content_hash,
                       'parser_version': preview.parser_version, 'html': preview.html, 'error': preview.error, 'kind': preview.kind}
                      for url, preview in sorted(document_preview_map(tender, urls).items())]})


def _staged_input_fingerprint(tender, enricher):
    from tenders.calculation_v2_pipeline import _fingerprint
    return _fingerprint({'input': _document_input_fingerprint(tender), 'contract': enricher.STAGED_CONTRACT,
        'assembly': enricher.SPECIFICATION_ASSEMBLY, 'model': enricher.model,
        'thinking': enricher.thinking, 'effort': enricher.reasoning_effort})


def _publish_intake(job):
    from tenders.gateway_budget import reconcile_intake_billing
    reconcile_intake_billing(job)
    job.diagnostics['published_revision'] = job.diagnostics.get('published_revision', 0) + 1
    job.save(update_fields=['diagnostics', 'updated_at'])


def _save_intake_proposals(job, result, *, incomplete, verified_parent_ids=None):
    from tenders.models import TenderSourceItem, TenderCommercialItem, CalculationComponent
    result['created'] = [item for item in result['created'] if not item.is_active and item.source_type not in {'document_extraction', 'document_enrichment'}]
    ids = [item.pk for item in result['created']]
    with transaction.atomic():
        Tender.objects.select_for_update().get(pk=job.tender_id)
        previous = TenderSourceItem.objects.filter(tender_id=job.tender_id, source_type='document_proposal', is_active=False).exclude(pk__in=ids)
        if incomplete:
            previous = previous.filter(parent_id__in=[item.parent_id for item in result['created']])
        if ids or (not incomplete and result.get('state') == 'no_change') or previous.filter(metadata__analysis_job_id=job.pk).exists():
            job.diagnostics.setdefault('superseded_pending_proposals', []).extend(json.loads(json.dumps(list(previous.values()), default=str)))
            job.save(update_fields=['diagnostics', 'updated_at'])
            prior_ids = list(previous.values_list('pk', flat=True))
            for prior in previous:
                prior.source_type = "document_superseded"
                prior.metadata = {**prior.metadata, "superseded_by_job_id": job.pk}
                prior.save(update_fields=["source_type", "metadata"])
            # Only historical preview goods are retired; their IDs, components,
            # route plans and prices remain in the database.
            drafts = TenderCommercialItem.objects.filter(tender_id=job.tender_id,
                source_items__pk__in=prior_ids, status='draft', provenance__draft=True)
            CalculationComponent.objects.filter(commercial_item__in=drafts, status='active').update(status='superseded')
            drafts.update(status='superseded')
        for item in result['created']:
            item.source_type = 'document_proposal'
            item.metadata = {**item.metadata, 'analysis_incomplete': incomplete and (verified_parent_ids is None or item.parent_id not in verified_parent_ids), 'analysis_job_id': job.pk}
            item.save(update_fields=['source_type', 'metadata'])
    job.diagnostics['proposal_ids'] = ids


def _staged_document_analysis(job, enricher):
    from tenders.calculation_v2_pipeline import document_analysis_sources, assess_quality, enrich_suspicious_tender
    from .national_regime import document_item, resolve_item
    from .notification import parse_notification
    sources = list(document_analysis_sources(job.tender)[0].values())
    _refresh_phase(job, 'documents', 'Читаем документы…')
    prepared = enricher.prepare_stages(job.tender, sources, assess_quality(job.tender, sources)['documents'])
    fingerprint = _staged_input_fingerprint(job.tender, enricher)
    stages = job.diagnostics.setdefault('stages', {})
    stages['documents'] = {'state': 'complete', 'result': prepared, 'cost_rub': '0'}
    job.diagnostics['analysis_gaps'] = [{'stage': 'documents', 'name': doc['name'], 'reason': doc.get('error') or '; '.join(doc.get('warnings') or []) or 'Документ прочитан не полностью.'} for doc in getattr(enricher, 'input_gaps', [])]
    _publish_intake(job)
    candidates = type(job).objects.filter(tender=job.tender, diagnostics__staged_input_fingerprint=fingerprint,
        diagnostics__enrichment_state__in=['needs_review', 'no_change', 'no_data']).exclude(pk=job.pk).order_by('-pk')
    previous = next((candidate for candidate in candidates if all(
        candidate.diagnostics.get('stages', {}).get(name, {}).get('state') == 'complete'
        and candidate.diagnostics['stages'][name].get('outcome') != 'source_only'
        for name in ('structure', 'national_regime', 'tz'))
        and not any(gap.get('stage') in {'source_binding', 'structure', 'national_regime', 'tz'} for gap in candidate.diagnostics.get('analysis_gaps', []))), None)
    from django.conf import settings
    # A completed historical job is not evidence of current complete applicability.
    # Compare the exact current document references, not just the old job's status.
    if previous and settings.CALCULATION_V2_SOURCE_MEMORY_ENABLED:
        from tenders.source_memory import ADDRESS_CONTRACT
        saved = previous.diagnostics.get('source_reading') or {}
        if saved.get('address_contract') != ADDRESS_CONTRACT or not saved.get('binding_complete') or enricher.input_gaps:
            previous = None
        else:
            current_memory = enricher._prepare_source_memory(job)
            if not current_memory.binding_complete() or enricher.document_evidence.restored_refs != saved.get('records'):
                previous = None
    adopted = False
    if previous and previous.diagnostics.get('source_reading', {}).get('storage') != 'documents':
        legacy_reading = previous.diagnostics.get('source_reading', {})
        if legacy_reading:
            adopted = enricher.adopt_source_memory(job, legacy_reading)
            if not adopted:
                previous = None
        elif previous.diagnostics.get('tender_conditions'):
            previous = None
    if previous:
        for key in ('source_reading', 'tender_conditions'):
            if key in previous.diagnostics and not adopted:
                job.diagnostics[key] = previous.diagnostics[key]
        job.diagnostics["analysis_gaps"].extend(gap for gap in previous.diagnostics.get("analysis_gaps", []) if gap.get("stage") in {"structure", "national_regime", "tz"})
        for key in ('structure', 'national_regime', 'tz'):
            old = previous.diagnostics.get('stages', {}).get(key)
            if old:
                stages[key] = {'state': 'complete', 'result': old['result'], 'reused_from': previous.pk, 'cost_rub': '0'}
        job.diagnostics.update(document_analysis_reused=previous.pk, staged_input_fingerprint=fingerprint, intake_contract=enricher.STAGED_CONTRACT,
            document_input_fingerprint=_document_input_fingerprint(job.tender), enrichment_state=previous.diagnostics['enrichment_state'], structure_requires_review=previous.diagnostics.get("structure_requires_review", []))
        _publish_intake(job)
        _refresh_shared_risk(job, enricher)
        return {'created': [], 'state': previous.diagnostics['enrichment_state'], 'diagnostics': []}

    if getattr(settings, 'CALCULATION_V2_SOURCE_MEMORY_ENABLED', False):
        from tenders.services import TenderAIError
        for active_stage, execute in (('source_reading', enricher.read_source_memory), ('source_binding', enricher.bind_source_memory)):
            if active_stage == 'source_binding' and not hasattr(enricher, 'source_memory'):
                continue
            try:
                execute(job)
            except (ValueError, TenderAIError) as exc:
                stages[active_stage] = {**stages.get(active_stage, {}), 'state': 'waiting_budget' if job.diagnostics.get('awaiting_budget') else 'failed', 'outcome': 'source_only', 'warning': str(exc)}
                job.diagnostics['analysis_gaps'].append({'stage': active_stage, 'reason': str(exc)})
                _publish_intake(job)
    # A legacy content-only reading is not yet a classification. Risk consumes
    # the same current addresses, including the independently accepted conditions.
    # Binding errors are caught above; they must not suppress independent risk.
    _refresh_shared_risk(job, enricher)

    def ask(name, label, instruction, task, validator, limit, fallback):
        from tenders.services import TenderAIError
        _refresh_phase(job, name, label)
        if enricher.document_images:
            instruction += '\nИзображения приложены в порядке image_indexes. Прочитай их вместе с текстом. Для цитаты со скана укажи section: «Страница N» из visual_pages; для встроенного рисунка — «Изображение N» из image_indexes. Не выдавай предположение по изображению за установленное требование.'
        rows = []
        try:
            if job.diagnostics.get('awaiting_budget') or job.diagnostics.get('billing_uncertain'):
                raise ValueError('Доступные сведения сохранены; новые запросы приостановлены.')
            requested = list(enricher.stage_sources) if name == 'structure' else task.get('goods', [])
            identity = (lambda item: item) if name == 'structure' else (lambda item: item['key'])
            field = 'source_id' if name == 'structure' else 'key'
            wanted = {identity(item) for item in requested}
            order = {identity(item): index for index, item in enumerate(requested)}
            def record_id(row):
                value = row.get(field) if isinstance(row, dict) else None
                return value if type(value) is (int if name == 'structure' else str) else None
            def ordered(rows):
                return sorted(rows, key=lambda row: order.get(record_id(row), len(order)))
            def subset_task(batch):
                subset = {**task}
                if name == 'structure':
                    subset['requested_source_ids'] = batch
                else:
                    subset['goods'] = batch
                    keys = {good['key'] for good in batch}
                    for field in ('baseline_facts', 'notification_evidence'):
                        if field in subset:
                            subset[field] = {key: value for key, value in subset[field].items() if key in keys}
                return subset
            def recovered_records(segment):
                from tenders.calculation_v2_pipeline import closed_stage_records
                incomplete = segment.get('incomplete_response') or {}
                if incomplete.get('finish_reason') not in {'length', 'max_tokens'}:
                    return []
                rows = closed_stage_records(incomplete.get('content'))
                if not rows:
                    return []
                scope = segment.get('requested_keys')
                if scope is None:
                    # Historical replies have no manifest. Prove the original request exactly;
                    # a known source id alone does not prove the model was asked about it.
                    first = order.get(record_id(rows[0]))
                    if first is None:
                        return []
                    candidates = [task]
                    matched = next((candidate for candidate in candidates
                        if enricher.stage_request(name, instruction, candidate)[1] == segment.get('input_fingerprint')), None)
                    if matched is None:
                        return []
                    scope = matched.get('requested_source_ids', list(enricher.stage_sources)) if name == 'structure' else [good['key'] for good in matched.get('goods', [])]
                return rows if all(record_id(row) in scope for row in rows) else []
            saved, origins, ambiguous = {}, {}, set()
            history = type(job).objects.filter(tender=job.tender, diagnostics__staged_input_fingerprint=fingerprint).exclude(pk=job.pk).order_by('-pk')
            if hasattr(enricher, 'source_memory'):
                # Addressed requests reuse their own content fingerprints in ask_stage.
                history = type(job).objects.filter(tender=job.tender).exclude(pk=job.pk).order_by('-pk')
            current_document_fingerprint = _document_input_fingerprint(job.tender)
            for prior in history:
                old_stages = prior.diagnostics.get('stages', {})
                parent_stage = old_stages.get(name, {})
                legacy_bridge = (hasattr(enricher, 'source_memory') and name in {'structure', 'tz'}
                    and prior.diagnostics.get('document_input_fingerprint') == current_document_fingerprint
                    and prior.diagnostics.get('intake_contract') == 'intake-steps-v4-anchored-specification')
                compatible_sources = None
                if name != 'structure':
                    old_structure = old_stages.get('structure', {})
                    if old_structure.get('state') != 'complete' or old_structure.get('outcome') == 'source_only':
                        continue
                    def structures(rows):
                        normalized = [enricher.rebase_cached_structure(row, accepted_only=legacy_bridge)
                                      for row in (rows if isinstance(rows, list) else [])]
                        return {row['source_id']: (row.get('kind'), row.get('goods')) for row in normalized if row is not None}
                    structure_gaps = [gap for gap in prior.diagnostics.get('analysis_gaps', []) if gap.get('stage') == 'structure']
                    if any(type(gap.get('source_id')) is not int for gap in structure_gaps):
                        continue
                    invalid_sources = {gap['source_id'] for gap in structure_gaps}
                    before = structures(old_structure.get('result'))
                    after = structures(stages.get('structure', {}).get('result'))
                    compatible_sources = {good['key'] for good in task.get('goods', [])
                        if good['source_id'] not in invalid_sources and before.get(good['source_id']) == after.get(good['source_id'])
                        and before.get(good['source_id'], (None,))[0] == good['kind']}
                # Source-only fallback gaps describe missing replies, not the intact saved pieces.
                invalid = [gap for gap in prior.diagnostics.get('analysis_gaps', []) if gap.get('stage') == name
                           and gap.get('affects_specification') is not False
                           and not (name == 'tz' and enricher.commercial_specification_field(gap.get('name')))] if parent_stage.get('outcome') != 'source_only' else []
                if any(type(gap.get(field)) is not (int if name == 'structure' else str) for gap in invalid):
                    continue
                rejected = {gap[field] for gap in invalid}
                job_records, conflicts = {}, set()
                for key, segment in old_stages.items():
                    if key != name and not key.startswith(name + ':'):
                        continue
                    if not hasattr(enricher, 'source_memory'):
                        enricher._remember_context_usage(segment.get('usage'))
                    if segment.get('outcome') == 'source_only' or segment.get('partial_window'):
                        continue
                    records = segment.get('result') if segment.get('state') in {'complete', 'pending_validation'} else recovered_records(segment)
                    if not isinstance(records, list):
                        continue
                    expected_fingerprints = enricher.record_fingerprints(name, instruction, task, segment.get('dependencies', [])) if hasattr(enricher, 'source_memory') and not legacy_bridge else {}
                    for row in records:
                        identity_key = record_id(row)
                        if hasattr(enricher, 'source_memory') and not legacy_bridge:
                            if segment.get('record_fingerprints', {}).get(str(identity_key)) != expected_fingerprints.get(str(identity_key)) or str(identity_key) not in expected_fingerprints:
                                continue
                        if name == 'structure':
                            row = enricher.rebase_cached_structure(row, accepted_only=legacy_bridge)
                            if row is None:
                                continue
                        elif legacy_bridge and name == 'tz':
                            row = enricher.adapt_legacy_specification(row)
                            if row is None:
                                continue
                        scope = segment.get('requested_keys')
                        if scope is not None and identity_key not in scope:
                            continue
                        if identity_key in wanted - rejected and (compatible_sources is None or identity_key in compatible_sources):
                            if identity_key in job_records and job_records[identity_key] != row:
                                conflicts.add(identity_key)
                            job_records[identity_key] = row
                ambiguous.update(conflicts - saved.keys())
                for identity_key, row in job_records.items():
                    if identity_key not in saved and identity_key not in ambiguous:
                        saved[identity_key], origins[str(identity_key)] = row, prior.pk
            remaining = [item for item in requested if identity(item) not in saved]
            batches = (enricher.plan_stage_tasks(instruction, subset_task, remaining, limit, purpose=name)
                       if remaining and hasattr(enricher, 'source_memory') else [remaining] if remaining else [])
            if saved and not remaining:
                rows = [saved[identity(item)] for item in requested]
                stages[name] = {'state': 'pending_validation', 'result': rows, 'reused_records': origins, 'cost_rub': '0'}
                validated = validator(rows)
            elif batches:
                rows, children = list(saved.values()), []
                queue = list(batches)
                while queue:
                    batch = queue.pop(0)
                    index = len(children) + 1
                    child = name if not children and not queue and not saved else f'{name}:{index}'
                    subset = subset_task(batch)
                    job.diagnostics['refresh']['label'] = f'{label} {index}/{len(children) + len(queue) + 1}'
                    _publish_intake(job)
                    try:
                        reply, metrics = enricher.ask_stage(job, child, instruction, subset, output_tokens=limit)
                    except ValueError:
                        if stages.get(child, {}).get('provider_call_happened') is False and len(batch) > 1:
                            middle = len(batch) // 2
                            queue[:0] = [batch[:middle], batch[middle:]]
                            continue
                        raise
                    stages[child] = {**metrics, 'completed_tasks': len(children) + 1, 'remaining_tasks': len(queue)}
                    children.append(child)
                    rows.extend(reply)
                    _publish_intake(job)
                stages[name] = {**(stages.get(name, {}) if children == [name] else {'cost_rub': '0'}), 'state': 'pending_validation', 'result': rows, 'batches': [child for child in children if child != name], 'reused_records': origins}
                rows[:] = ordered(rows)
                validated = validator(rows)
                for child in children:
                    stages[child]['state'] = 'complete'
            else:
                rows, metrics = enricher.ask_stage(job, name, instruction, task, output_tokens=limit)
                stages[name] = metrics
                job.save(update_fields=['diagnostics', 'updated_at'])
                validated = validator(rows)
        except (ValueError, TenderAIError) as exc:
            job.diagnostics['analysis_gaps'].append({'stage': name, 'reason': str(exc)})
            stages[name] = {**stages.get(name, {}), 'outcome': 'source_only', 'warning': str(exc)}
            validated = validator(rows) if rows and name in {'structure', 'tz'} else fallback()
        stages[name]['state'] = 'waiting_budget' if job.diagnostics.get('awaiting_budget') else 'complete'
        return validated

    structure_instruction = '''Задача только структуры поставки. Прочитай извещение И ВСЕ документы; для КАЖДОГО working_item верни ровно одну запись; если task.requested_source_ids передан, верни ТОЛЬКО эти позиции, остальные будут разобраны отдельно с теми же документами. Раздели готовое изделие с комплектностью и набор самостоятельных товаров по смыслу, а не по слову в названии. Принадлежности, расходники, документы и штатная упаковка основного готового изделия — его комплектность. Набор разных самостоятельных изделий — kit, каждый товар отдельным элементом goods, включая отдельно описанную изготовляемую упаковку набора. Не требуй буквального слова «самостоятельные» в документе. Прежние характеристики могут ошибочно содержать разные товары как вложенные словари: обязательно переоцени такую структуру. Нельзя отвечать items:[] или пропускать позиции, даже если нет новых характеристик. Если данных недостаточно — unclear с объяснением, одна целая позиция. Количество внутри набора бери из документа с обоснованием, не выдумывай единицу при отсутствии основания. Не извлекай все характеристики и 1875 на этом шаге. Формат {"items":[{"source_id":integer,"kind":"finished|kit|unclear","name":"краткое название исходной поставки","reason":"обоснование структуры","evidence":[{"doc_id":integer,"quote":"ОДИН дословный непрерывный фрагмент ячейки/абзаца","section":"раздел/таблица"}],"goods":[{"commercial_item_id":integer|null,"component_id":integer|null,"accepted_source_item_id":integer|null,"is_new_product":boolean,"name":"товар","quantity_per_parent":number,"unit":"единица"}]}]}. Для evidence копируй текст дословно, не соединяй разные ячейки через двоеточия/тире/точки с запятой и не вставляй многоточия. Если основания в разных местах — отдельные объекты evidence. Для unclear evidence может быть пустым. Для finished/unclear goods содержит один готовый товар, его название можно нормализовать; для kit перечисли ВСЕ составляющие. Цена принадлежит исходной поставке, цены частей не придумывай.'''
    structure_instruction += "\n" + enricher.PRODUCT_NAMING_RULE + (
        "\nВ working_items.accepted_items переданы уже принятые товары. Для того же товара обязательно верни "
        "commercial_item_id и component_id из одной записи независимо от уточнения названия, порядка и количества. "
        "accepted_source_item_id — ссылка на доказательство; используй её как совместимую ссылку только если постоянные ID не переданы. "
        "Сопоставляй по всему содержимому и источникам. Не придумывай ID. Только для действительно нового товара верни "
        "commercial_item_id=null, component_id=null, accepted_source_item_id=null и is_new_product=true. Неоднозначное соответствие не угадывай. "
        "Характеристики, убранные из названия, должны остаться в ТЗ с источниками, а не исчезнуть."
    )
    if os.getenv('PSADMIN_ITEM_COLLECTION_ONLY') == '1':
        goods = enricher.reconcile_structure([])
        enricher.validation_gaps = []
        stages['structure'] = {'state': 'deferred', 'cost_rub': '0'}
        job.diagnostics['structure_requires_review'] = [good['source_id'] for good in goods]
    else:
        goods = ask('structure', 'Определяем товары и состав наборов…', structure_instruction, {}, enricher.reconcile_structure, min(16000, 5000 + len(sources)*600), lambda: enricher.reconcile_structure([]))
        job.diagnostics['analysis_gaps'].extend(enricher.validation_gaps)
        job.diagnostics["structure_requires_review"] = [good["source_id"] for good in goods if good["kind"] == "unclear"]
        # Intermediate results belong to the saved analysis, not a second
        # generation of proposed working products.
        _publish_intake(job)

    if os.getenv('PSADMIN_ITEM_COLLECTION_ONLY') != '1':
        from .national_regime import notification_item_regime
        native = {}
        for good in goods:
            native[good['key']] = notification_item_regime(enricher.stage_sources[good['source_id']])
        unchecked = [good for good in goods if resolve_item(native[good['key']], component=good['kind']=='kit')['status'] == 'unknown']
        national = {}
        _refresh_phase(job, 'national_regime', 'Проверяем требования 1875…')
        if unchecked and any('1875' in doc.get('evidence_text', '') for doc in enricher.stage_documents):
            def verify_national(rows):
                documents = {doc['url']: {**doc, 'text': doc.get('evidence_text', '')} for doc in enricher.stage_documents}
                result = {}
                for good in unchecked:
                    matches = [row for row in rows if isinstance(row, dict) and row.get('key') == good['key']]
                    try:
                        if len(matches) != 1:
                            raise ValueError('Проверка 1875 не дала однозначного ответа по товару.')
                        row = matches[0]
                        if (row.get('status') not in {'ban', 'restriction', 'advantage', 'none', 'unknown'}
                                or not isinstance(row.get('basis'), list)
                                or any(not isinstance(basis, dict) for basis in row['basis'])):
                            raise ValueError('Некорректный формат основания 1875.')
                        evidence = []
                        for basis in row['basis']:
                            if hasattr(enricher, 'source_memory'):
                                proof = enricher.stage_quote(basis, source_id=good['source_id'], purpose='national_regime')
                                evidence.append({**basis, 'source_url': proof['document_url'],
                                                 'page_or_section': proof['page_or_section'],
                                                 'document_ref': proof.get('document_ref')})
                            else:
                                doc = enricher.document_lookup.get(basis.get('doc_id'))
                                evidence.append({**basis, 'source_url': doc['url'] if doc else ''})
                        result[good['key']] = document_item({'status': row['status'], 'basis': evidence}, documents,
                                                           name=good['name'], component=good['kind']=='kit')
                    except (ValueError, TypeError, KeyError) as exc:
                        job.diagnostics['analysis_gaps'].append({'stage': 'national_regime', 'key': good['key'],
                            'reason': str(exc), 'affects_specification': False})
                return result
            national = ask('national_regime', 'Проверяем требования 1875…',
                '''Определи только подтверждённые требования заказчика по ПП1875 для каждого переданного товара. Не делай вывод по коду/названию или общему знанию закона. Если явного требования нет — unknown. Формат {"items":[{"key":"ключ товара","status":"ban|restriction|advantage|none|unknown","basis":[{"doc_id":integer,"quote":"точная цитата с требованием, 1875 и названием товара либо явным применением ко всем товарам","page_or_section":"раздел","scope":"item|all_items"}]}]}. Не переноси требование к набору автоматически на части. Для unknown basis пустой.''',
                {'goods': unchecked, 'notification_evidence': {good['key']: native[good['key']] for good in unchecked}},
                verify_national, min(16000, 10000 + len(unchecked)*400), lambda: {})
        else:
            stages['national_regime'] = {'state': 'complete', 'result': [], 'cost_rub': '0'}
        # Confirmed 1875 facts travel through the final shared proposal writer,
        # never a separate name-based update of intermediate drafts.
        _publish_intake(job)

    else:
        national = {}
        stages['national_regime'] = {'state': 'deferred', 'cost_rub': '0'}

    instruction = """Собери сведения из всех доступных источников для каждого товара task.goods и предложи пользователю понятное, полное описание. Верни одну запись для каждого key, даже если дополнений нет. Ни извещение, ни документ не имеют безусловного приоритета. Исходные сведения сохраняются программой автоматически, пропуск в ответе их не удаляет. Добавляй новые факты через new; подтверждённое уточнение известного факта предложи через merge с baseline_refs, точным document_value и объяснением. Неразрешённое противоречие помечай conflict, сохраняя оба основания. Предпочитай более читаемое и полное подтверждённое значение; новизну редакции учитывай только при наличии основания, не угадывай по имени файла. Не придумывай требования и избегай бессмысленного повторения одинаковых сведений.

Для товара из набора (kind=kit) характеристики извещения относятся к набору целиком. Привязывай их к составляющей только если это явно следует из исходных данных: укажи notification_refs с номерами фактов и точным исходным значением. Не присваивай сомнительные характеристики составляющим.

Формат: {"items":[{"key":"ключ товара","characteristics":[{"name":"характеристика","value":"предлагаемое подтверждённое значение","resolution":"new|merge|conflict","baseline_refs":[],"notification_refs":[],"document_value":"точное значение документа для уточнения или расхождения","reason":"объяснение уточнения или расхождения","quote":"точная цитата документа","scope":"product|completeness"}]}]}. Для сведения исключительно из извещения в составе набора укажи notification_refs, без ссылки на документ. Не изменяй состав товаров и не делай выводов по 1875."""
    if hasattr(enricher, 'source_memory'):
        instruction += "\nvalue и quote скопируй дословно из одного выбранного фрагмента; не объединяй значения разных фрагментов."
    elif hasattr(enricher, 'source_fragments'):
        instruction += "\nДля каждого дополнения верни fragment_id из документа: у абзаца это поле fragment_id, у строки таблицы — соответствующий элемент row_fragment_ids, у изображения — из image_fragments. Не придумывай ID. value и quote скопируй дословно из одного выбранного фрагмента; для таблицы скопируй значение из той же строки. Не объединяй значения из разных фрагментов в одну запись. Номер документа не нужен."
    else:
        instruction += "\nДля каждого дополнения укажи doc_id, точную цитату quote и раздел section."
    instruction += "\n" + enricher.PRODUCT_NAMING_RULE + (
        "\nДля товара с accepted_source_item_id baseline_facts — его собственное принятое ТЗ, "
        "а не свойства набора. Сохраняй его; предлагай только факты, реально дополняющие или меняющие известные. "
        "Не дублируй в ТЗ сведения, уже представленные в отдельных полях карточки. Цена за единицу и стоимость позиции — поля экономики, не характеристики ТЗ; не возвращай их. "
        "Если дополнений нет, верни пустой characteristics. Не добавляй новые сведения без подтверждения в источнике."
    )
    baseline_task = {good['key']: [{'id': index, 'name': fact['name'], 'value': fact['value']}
        for index, fact in enumerate(enricher.good_baseline(good))] for good in goods}
    specifications = ask('tz', 'Сопоставляем ТЗ и извещение по каждому товару…', instruction,
        {'goods': goods, 'baseline_facts': baseline_task}, lambda rows: enricher.reconcile_specifications(rows, goods), 32000, lambda: enricher.reconcile_specifications([], goods))
    job.diagnostics['analysis_gaps'].extend(enricher.specification_gaps)
    enricher.prepared_entries(goods, specifications, national)
    result = enrich_suspicious_tender(job.tender, assess_quality(job.tender, sources), enricher)
    if result['state'] in {'validation_failure', 'system_extraction_failure'}:
        raise ValueError('ТЗ не прошло проверку: ' + str(enricher.diagnostics.get('final_failure_reason') or result['state']))
    gaps = job.diagnostics.get('analysis_gaps', [])
    # The writer only receives validated additions. A missing characteristic
    # or legal annotation is a separate coverage gap, not a reason to block
    # review of a proven composition and independent technical facts.
    blocked_parents = {gap.get('source_id') for gap in gaps if gap.get('stage') == 'structure'}
    retained_parents = {good['source_id'] for good in goods if good.get('retained_composition')}
    verified_parent_ids = ({good['source_id'] for good in goods if good['kind'] != 'unclear'}
        - {good['source_id'] for good in goods if good['kind'] == 'unclear'}
        - (blocked_parents - retained_parents))
    _save_intake_proposals(job, result, incomplete=any(gap.get('stage') != 'risk' for gap in gaps), verified_parent_ids=verified_parent_ids)
    if stages['structure'].get('outcome') == 'source_only' and not result['created']:
        result['state'] = 'structure_incomplete'
    job.diagnostics.update(enrichment_state=result['state'], staged_input_fingerprint=fingerprint,
        document_input_fingerprint=_document_input_fingerprint(job.tender), intake_contract=enricher.STAGED_CONTRACT)
    _publish_intake(job)
    return result


def _refresh_intake_profile(job, *, stage='profile', max_cost_rub=None):
    """The existing profile agent consumes the same notice and verified working facts."""
    from .profile_triage import profile_disposition, triage_tenders
    if not FilterSettings.load().profile_triage_enabled or job.tender.status != Tender.NEW or job.tender.review != Tender.UNREVIEWED:
        return 'review'
    _refresh_phase(job, stage, 'Проверяем соответствие профилю…')
    metrics = {}
    triage_tenders([job.tender_id], max_cost_rub=max_cost_rub, diagnostics=metrics)
    job.tender.refresh_from_db(fields=['profile_signal','profile_reason','profile_model','profile_assessment','profile_checked_at'])
    calls = metrics.get('calls') or []
    job.diagnostics.setdefault('stages', {})[stage] = {
        'state': 'complete', **(calls[0] if len(calls) == 1 else {}),
        'cost_rub': metrics.get('cost_rub', '0'), 'result': {'verdict': profile_disposition(job.tender)}}
    if metrics.get('warning'):
        job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'profile', 'reason': metrics['warning']})
    _publish_intake(job)
    return profile_disposition(job.tender)


def _refresh_shared_risk(job, enricher):
    from .risk_assessment import refresh_risk_from_conditions
    from tenders.services import TenderAIError
    if job.tender.law != 'fz44' or job.tender.source != Tender.EIS:
        return
    _refresh_phase(job, 'risk', 'Оцениваем условия закупки…')
    try:
        refresh_risk_from_conditions(job, enricher)
    except (ValueError, TenderAIError) as exc:
        job.diagnostics.setdefault('stages', {}).setdefault('risk', {}).update(state='partial', warning=str(exc))
        job.tender.risk_error = str(exc)[:300]
        job.tender.save(update_fields=['risk_error'])
        job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'risk', 'reason': str(exc), 'affects_specification': False})
    from django.conf import settings
    risk_stage = job.diagnostics.get('stages', {}).get('risk') or {}
    if settings.CALCULATION_V2_SOURCE_MEMORY_ENABLED and risk_stage.get('state') == 'partial' and not any(
            gap.get('stage') == 'risk' for gap in job.diagnostics.get('analysis_gaps', [])):
        job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'risk',
            'reason': risk_stage.get('warning') or 'Оценка рисков не завершена.',
            'affects_specification': False})
    _publish_intake(job)


def _run_document_analysis(job_id, *, enricher=None, router=None):
    """One existing background job: notification → documents/TZ → 1875 → saved routes."""
    import json
    import os
    import threading
    from decimal import Decimal
    from django.db import close_old_connections
    from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, GatewayBatchRouter, assess_quality, enrich_suspicious_tender, ingest_source_items, route_tender_batch
    from tenders.models import TenderComputeJob, TenderSourceItem

    close_old_connections()
    stop = threading.Event()
    def heartbeat():
        while not stop.wait(5):
            close_old_connections()
            try:
                TenderComputeJob.objects.filter(pk=job_id, status__in=["preparing_input", "running", "routing", "preparing"]).update(updated_at=timezone.now())
            except Exception:
                logger.exception("Intake heartbeat failed for job %s", job_id)
            finally:
                close_old_connections()
    pulse = threading.Thread(target=heartbeat, daemon=True)
    pulse.start()
    job = None
    try:
        job = TenderComputeJob.objects.select_related("tender").get(pk=job_id)
        job.started_at = job.started_at or timezone.now()
        job.completed_at = None
        job.error = {}
        job.save(update_fields=["started_at", "completed_at", "error"])
        warnings = []
        from tenders.gateway_budget import optional_cost_limit, remaining_cost_limit, minimum_cost_limit
        total_cap = optional_cost_limit(job.diagnostics.get('max_total_cost_rub', os.getenv("CALCULATION_V2_INTAKE_MAX_COST_RUB")))
        document_cap = optional_cost_limit(os.getenv("CALCULATION_V2_DOCUMENT_MANUAL_MAX_COST_RUB"))
        route_cap_setting = optional_cost_limit(os.getenv("CALCULATION_V2_ROUTE_MAX_COST_RUB"))
        profile_cost = Decimal('0')
        routes_only = bool(job.diagnostics.get("routes_only"))
        items_only = os.getenv("PSADMIN_ITEM_COLLECTION_ONLY") == "1"
        if not routes_only:
            _refresh_phase(job, "notification", "Обновляем извещение…")
            previous = job.tender.notification_raw
            from .notification import parse_notification
            card = parse_notification(previous) if previous else {}
            needs_notification = not card.get("items") or not card.get("documents") or not card.get("customer", {}).get("name") or bool(job.tender.notification_error)
            if not previous or (job.trigger == "manual_document_refresh" and needs_notification):
                fetched = notification_for(job.tender, force=True)
                if not fetched and job.tender.law == "fz44":
                    if not previous:
                        raise ValueError("Не удалось загрузить извещение. Повторите обновление позже.")
                    warnings.append("Извещение не обновлено: ЕИС не ответила; использованы сохранённые данные.")
            from .risk_assessment import save_preliminary_risk
            if save_preliminary_risk(job.tender):
                job.diagnostics.setdefault('stages', {})['risk_preliminary'] = {'state': 'complete', 'cost_rub': '0'}
                _publish_intake(job)
            if job.trigger == "manual_document_refresh":
                extras_for(job.tender)
        sources = ingest_source_items(job.tender)
        if not sources:
            raise ValueError("В извещении не получен перечень товаров. Повторите обновление после загрузки данных.")
        result = {"created": [], "state": "no_change", "diagnostics": []}
        job.diagnostics.setdefault('stages', {})['notification'] = {'state': 'complete', 'cost_rub': '0'}
        _publish_intake(job)
        if not routes_only and not items_only:
            disposition = _refresh_intake_profile(job, max_cost_rub=total_cap / 2 if total_cap is not None else None)
            profile_cost = Decimal(str(job.diagnostics.get('stages', {}).get('profile', {}).get('cost_rub', 0)))
            if disposition == 'not_fit' and job.trigger != 'manual_document_refresh':
                job.status, job.error = 'ready', {}
                job.diagnostics.update(profile_excluded=True, refresh={'stage': 'complete', 'label': 'Не по профилю', 'warnings': []})
                return job
        if not routes_only and (enricher is None or isinstance(enricher, GatewayDocumentEnricher)):
            budget = minimum_cost_limit(document_cap, remaining_cost_limit(total_cap, profile_cost))
            enricher = enricher or GatewayDocumentEnricher(max_cost_rub=budget)
            enricher.max_cost_rub = minimum_cost_limit(enricher.max_cost_rub, budget)
            from tenders.services import TenderAIError
            try:
                result = _staged_document_analysis(job, enricher)
            except (ValueError, TenderAIError) as exc:
                stage = job.diagnostics.get('refresh', {}).get('stage', 'documents')
                job.diagnostics.setdefault('analysis_gaps', []).append({'stage': stage, 'reason': str(exc)})
                job.diagnostics.setdefault('stages', {}).setdefault(stage, {}).update(state='partial', warning=str(exc))
                result = {'created': [], 'state': 'document_reading_incomplete', 'diagnostics': []}
                job.diagnostics['enrichment_state'] = result['state']
                _publish_intake(job)
        elif not routes_only:
            _refresh_phase(job, "documents", "Читаем документы…")
            before = _document_input_fingerprint(job.tender)
            previous = TenderComputeJob.objects.filter(tender=job.tender, diagnostics__document_input_fingerprint=before,
                diagnostics__enrichment_state__in=["no_change", "no_data", "needs_review"]).exclude(pk=job.pk).order_by("-pk").first()
            reusable = previous and previous.diagnostics.get("enrichment_state") in {"no_change", "no_data", "needs_review"}
            if reusable:
                job.diagnostics["document_analysis_reused"] = previous.pk
                result["state"] = "no_change"
            else:
                budget = minimum_cost_limit(document_cap, remaining_cost_limit(total_cap, profile_cost))
                enricher = enricher or GatewayDocumentEnricher(max_cost_rub=budget)
                enricher.progress_callback = lambda: _refresh_phase(job, "tz", "Сверяем ТЗ с документами…")
                result = enrich_suspicious_tender(job.tender, assess_quality(job.tender, sources), enricher)
                job.diagnostics.update(enrichment=result["diagnostics"], enrichment_state=result["state"])
                if result["state"] in {"system_extraction_failure", "validation_failure", "budget_blocked", "budget_exceeded", "unpriced_model", "document_reading_incomplete"}:
                    job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'documents',
                        'reason': 'Разбор документов не завершён; прежние товары и ТЗ сохранены.'})
                else:
                    _save_intake_proposals(job, result, incomplete=False)
            job.diagnostics["document_input_fingerprint"] = _document_input_fingerprint(job.tender)
            job.diagnostics.setdefault("enrichment_state", result["state"])
            _refresh_phase(job, "national_regime", "Проверяем требования 1875…")
            from .national_regime import tender_items
            job.diagnostics["national_regime_items"] = len(tender_items(job.tender))
        if not routes_only:
            from .risk_assessment import save_preliminary_risk
            save_preliminary_risk(job.tender)
            if isinstance(enricher, GatewayDocumentEnricher) and 'risk' not in job.diagnostics.get('stages', {}):
                _refresh_shared_risk(job, enricher)
        if items_only and not routes_only:
            job.diagnostics['items_only'] = True
            job.diagnostics.setdefault('stages', {})['routing'] = {'state': 'deferred', 'cost_rub': '0'}
            job.status = 'needs_review'
            job.diagnostics['refresh'] = {'stage': 'complete', 'label': 'Сведения о товарах собраны · требуется проверка'}
            return job
        if not routes_only and result.get('created') and not job.diagnostics.get('awaiting_budget') and not job.diagnostics.get('billing_uncertain'):
            _refresh_intake_profile(job, stage='profile_after_tz', max_cost_rub=remaining_cost_limit(total_cap, profile_cost + Decimal(str(getattr(enricher, 'cost_rub', 0) or 0))))
            profile_cost += Decimal(str(job.diagnostics.get('stages', {}).get('profile_after_tz', {}).get('cost_rub', 0)))
            from .profile_triage import profile_disposition
            if profile_disposition(job.tender) == 'not_fit' and job.tender.status == Tender.NEW and job.tender.review == Tender.UNREVIEWED and job.trigger != 'manual_document_refresh':
                job.status, job.error = 'ready', {}
                job.diagnostics.update(profile_excluded=True, refresh={'stage': 'complete', 'label': 'Не по профилю', 'warnings': []})
                return job
        from tenders.document_enrichment import document_proposal_changes
        pending_proposals = any(document_proposal_changes(item) for item in
            TenderSourceItem.objects.filter(tender=job.tender, source_type="document_proposal", is_active=False).select_related("parent"))
        _refresh_phase(job, "routing", "Строим маршруты…", status="routing")
        route_cap = minimum_cost_limit(route_cap_setting, remaining_cost_limit(total_cap, profile_cost + Decimal(str(getattr(enricher, 'cost_rub', 0) or 0))))
        if router is None:
            router = GatewayBatchRouter(max_cost_rub=route_cap)
        if isinstance(router, GatewayBatchRouter):
            router.max_cost_rub = Decimal('0') if job.diagnostics.get('billing_uncertain') else minimum_cost_limit(router.max_cost_rub, route_cap)
        routing_started = timezone.now()
        from tenders.services import TenderAIError
        routing_failed = False
        try:
            decisions = route_tender_batch(job, router, include_proposals=pending_proposals)
        except (ValueError, TenderAIError) as exc:
            routing_failed = True
            decisions = []
            job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'routing',
                'reason': 'Данные сохранены, но маршрут пока не сформирован: ' + str(exc)})
        if getattr(router, 'diagnostics', {}).get('billing_uncertain'):
            job.diagnostics['billing_uncertain'] = True
        routing_failed = routing_failed or any(not decision.process_ids for decision in decisions) or any(
            gap.get('stage') == 'routing' for gap in job.diagnostics.get('analysis_gaps', []))
        job.diagnostics.setdefault('stages', {})['routing'] = {**getattr(router, 'diagnostics', {}), 'state': 'partial' if routing_failed else 'complete', 'started_at': routing_started.isoformat(), 'result': {'position_count': len(decisions)}}
        _publish_intake(job)
        if any(not decision.process_ids for decision in decisions):
            job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'routing', 'reason': 'Для части позиций не получен маршрут; они не считаются готовыми.'})
        if not routes_only and FilterSettings.load().profile_triage_enabled and job.tender.status == Tender.NEW and job.tender.review == Tender.UNREVIEWED:
            from .profile_triage import profile_is_current
            if not profile_is_current(job.tender):
                job.diagnostics.setdefault('analysis_gaps', []).append({'stage': 'profile', 'reason': 'Проверка соответствия профилю не получена.'})
        job.diagnostics.update(source_item_count=len(sources), derived_item_count=len(result["created"]), enrichment_used=bool(result["created"]), routing_item_count=len(decisions), routing=getattr(router, "diagnostics", {}), routes_only=routes_only)
        from django.conf import settings
        if settings.CALCULATION_V2_PREPARATION_ENABLED:
            _refresh_phase(job, "preparation", "Готовим прогрев кэша…", status="preparing")
            from tenders.preparation import plan_tender_preparation
            tasks, reused = plan_tender_preparation(job)
            job.diagnostics["preparation"] = {"task_count": len(tasks), "reused": reused}
        from tenders.document_enrichment import document_proposal_changes
        pending = bool(job.diagnostics.get("structure_requires_review")) or any(document_proposal_changes(item) for item in TenderSourceItem.objects.filter(tender=job.tender, source_type="document_proposal", is_active=False).select_related("parent"))
        job.diagnostics.setdefault("analysis_gaps", []).extend({"stage": "notification", "reason": warning} for warning in warnings)
        job.status = "needs_review" if pending or job.diagnostics.get("analysis_gaps") or any(item.needs_review for item in decisions) else "ready"
        job.error = {}
        job.diagnostics["refresh"] = {"stage": "complete", "label": "Обновлено", "warnings": warnings}
        if job.diagnostics.get('awaiting_budget'):
            job.status = 'partial'
            job.diagnostics['refresh'] = {'stage': 'paused', 'label': 'Прогресс сохранён · ожидает продолжения'}
    except Exception as exc:
        logger.exception("Tender refresh failed for job %s", job_id)
        job = job or TenderComputeJob.objects.get(pk=job_id)
        job.status, job.error = "partial", {"message": str(exc)[:1000], "class": type(exc).__name__, "retryable": True}
        phase = job.diagnostics.get('refresh', {}).get('stage')
        if phase and phase in job.diagnostics.get('stages', {}) and job.diagnostics['stages'][phase].get('state') != 'complete':
            job.diagnostics['stages'][phase]['state'] = 'failed'
        if router:
            job.diagnostics["routing"] = getattr(router, "diagnostics", {})
        if enricher:
            job.diagnostics.setdefault("enrichment", [getattr(enricher, "diagnostics", {})])
        job.diagnostics["refresh"] = {**job.diagnostics.get("refresh", {}), "failed": True}
    finally:
        stop.set()
        pulse.join(timeout=1)
        reroute_user_id = None
        if job:
            saved = TenderComputeJob.objects.filter(pk=job.pk).values_list("diagnostics", flat=True).first() or {}
            reroute_user_id = saved.get("reroute_requested_by")
            job.diagnostics.pop("reroute_requested_by", None)
            job.total_cost = Decimal(str(getattr(enricher, "cost_rub", 0) or 0)) + Decimal(str(getattr(router, "cost_rub", 0) or 0)) + sum((Decimal(str(job.diagnostics.get("stages", {}).get(stage, {}).get("cost_rub", 0))) for stage in ("profile", "profile_after_tz")), Decimal("0"))
            job.completed_at = timezone.now()
            from tenders.gateway_budget import reconcile_intake_billing
            reconcile_intake_billing(job)
            job.save(update_fields=["status", "error", "diagnostics", "total_cost", "completed_at", "updated_at"])
        close_old_connections()
        if reroute_user_id:
            from django.contrib.auth import get_user_model
            actor = get_user_model().objects.filter(pk=reroute_user_id, is_active=True, is_superuser=True).first()
            if actor:
                refresh_document_analysis(actor, job.tender_id, routes_only=True)
    return job


@transaction.atomic
def decide_all_document_proposals(user, tender_id, decision, proposal_ids):
    """Accept/reject exactly the reviewed proposal snapshot as one transaction."""
    _require_tender_admin(user)
    from tenders.models import TenderSourceItem
    tender = Tender.objects.select_for_update().get(pk=tender_id)
    _ensure_document_review_ready(tender)
    if not isinstance(proposal_ids, list) or not proposal_ids or any(type(value) is not int or value <= 0 for value in proposal_ids) or len(set(proposal_ids)) != len(proposal_ids):
        raise ValueError('Нужно передать проверенный список предложений')
    pending = list(TenderSourceItem.objects.select_for_update().filter(tender_id=tender_id, source_type='document_proposal').order_by('pk'))
    from tenders.document_enrichment import reviewable_document_proposals
    pending = reviewable_document_proposals(pending)
    if not pending or {item.pk for item in pending} != set(proposal_ids):
        raise ValueError('Предложения изменились; обновите карточку перед принятием')
    if decision not in {'accept', 'reject'}:
        raise ValueError('Нужно выбрать: принять все правки или отклонить все')
    parents = {item.parent_id for item in pending}
    if None in parents:
        raise ValueError('У предложения не указана исходная позиция')
    for parent_id in sorted(parents):
        decide_document_proposals(user, tender_id, parent_id, decision, schedule_routes=False)
    from tenders.models import TenderComputeJob
    from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
    latest = TenderComputeJob.objects.filter(tender_id=tender_id).order_by('-pk').first()
    if latest and latest.diagnostics.get('intake_contract'):
        extractor = GatewayDocumentEnricher()
        latest.diagnostics['review_decision'] = {'decision': decision, 'actor_id': user.pk, 'proposal_ids': proposal_ids}
        latest.diagnostics['staged_input_fingerprint'] = _staged_input_fingerprint(latest.tender, extractor)
        latest.save(update_fields=['diagnostics', 'updated_at'])
    if decision == "accept":
        transaction.on_commit(lambda: refresh_document_analysis(user, tender_id, routes_only=True))
    return {'tender_id': tender_id, 'decision': decision, 'changed': len(pending)}


def supports_number_lookup(number):
    """Only the verified direct EIS 44-FZ point lookup is available today."""
    return len(number) == 19 and number.isascii() and number.isdigit()


def tender_number_matches(number):
    """Exact local identity across lifecycle stages and the compact source index."""
    from .models import TenderHistory
    cards = list(Tender.objects.filter(purchase_number=number).only(
        "pk", "purchase_number", "title", "law", "source", "status", "review",
    ).order_by("pk"))
    history = list(TenderHistory.objects.filter(purchase_number=number, tender__isnull=True).only(
        "pk", "purchase_number", "title", "source", "law", "reason_text", "status",
    ).order_by("pk"))
    return cards, history


def _existing_number_import(number):
    cards, history = tender_number_matches(number)
    if len(cards) > 1:
        raise ValueError("Найдено несколько карточек с этим номером. Выберите нужную в поиске.")
    if cards:
        return {"tender_id": cards[0].pk, "created": False}
    if history:
        raise ValueError("Закупка уже есть в истории источников; новая карточка не создана.")
    return None


def import_tender_by_number(user, purchase_number):
    """Import one verified purchase through the existing intake mapping; never reset it."""
    _require_tender_admin(user)
    number = str(purchase_number or '').strip()
    if not supports_number_lookup(number):
        raise ValueError('Укажите номер закупки по 44-ФЗ: 19 цифр')
    existing = _existing_number_import(number)
    if existing:
        return existing
    try:
        record = gosplan.fetch_purchase(number)
    except gosplan.GosplanNotFoundError as exc:
        raise ValueError('Закупка пока не найдена в ЕИС. Попробуйте позже.') from exc
    except gosplan.GosplanError as exc:
        raise ValueError(f'Не удалось получить закупку из ЕИС: {exc}') from exc
    if not record:
        raise ValueError('Закупка пока не найдена в ЕИС. Попробуйте позже.')
    if str(record.get('purchase_number') or '').strip() != number or not str(record.get('object_info') or '').strip():
        raise ValueError('Источник не вернул полные данные нужной закупки. Тендер не создан.')
    with transaction.atomic():
        existing = _existing_number_import(number)
        if existing:
            return existing
        tender, created = Tender.objects.get_or_create(
            law='fz44', purchase_number=number,
            defaults={**_record_to_fields(record, timezone.now(), 'fz44'), 'source': Tender.EIS},
        )
    return {'tender_id': tender.pk, 'created': created}


def tender_viewable_by(user, tender):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return bool(tender.status == Tender.PUSHED and tender.estimates.filter(owner=user).exists())


def tender_refresh_status_for(user, tender_id, *, status=None, include_specification=True):
    """Shared read-only status for the card and assistant; spend is administrator-only."""
    from tenders.analysis_presentation import resolve_tender_analysis_status
    tender = status.tender if status else Tender.objects.get(pk=tender_id)
    if tender.pk != int(tender_id) or not tender_viewable_by(user, tender):
        raise ValueError("Тендер недоступен")
    status = status or resolve_tender_analysis_status(tender)
    from tenders.analysis_presentation import specification_status
    return {**({"specification": specification_status(tender)} if include_specification else {}), "tender_id": tender.pk, "code": status.code, "label": status.label,
        "kind": status.kind, "reason": status.reason, "revision": status.revision,
        "pending_count": status.pending_count, "processing": status.processing,
        "job_id": status.job_id, "issues": status.issues, "progress": status.progress,
        **({"cost": status.cost} if user.is_superuser else {})}


def source_route_for(user, tender_id, source_item_id):
    from tenders.calculation_v2_pipeline import source_route_snapshots
    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None or not tender_viewable_by(user, tender):
        raise ValueError("Тендер недоступен")
    route = source_route_snapshots(tender).get(source_item_id)
    if route is None:
        raise ValueError("Позиция не найдена в текущем списке товаров")
    return route


def intake_readiness_for(user):
    """The same all-incoming completion summary for the website, assistant and release check."""
    _require_tender_admin(user)
    from .intake_readiness import summarize
    selection = FilterSettings.objects.filter(pk=1).first()
    if selection is None:
        return summarize([])
    heavy = [field.name for field in Tender._meta.concrete_fields if field.name.endswith('_raw')]
    rows, _, _ = visible_found_tenders(
        Tender.objects.filter(status=Tender.NEW, review=Tender.UNREVIEWED).defer(*heavy),
        )
    return summarize(rows)
