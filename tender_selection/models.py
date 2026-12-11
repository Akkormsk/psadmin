from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, models, transaction
from django.utils import timezone
from .primary_search_defaults import default_primary_filters


class FilterSettings(models.Model):
    include_words = models.TextField(
        "Плюс-слова",
        blank=True,
        help_text="Через запятую или с новой строки. Тендер проходит, если в названии есть хотя бы одно. "
        "Знак + внутри — «все части сразу»: живых+цветов = оба слова. Пусто — берём все.",
    )
    exclude_words = models.TextField(
        "Минус-слова",
        blank=True,
        help_text="Через запятую или с новой строки. Если в названии есть хотя бы одно — тендер скрывается.",
    )
    min_price = models.DecimalField("Минимальная НМЦК, ₽", max_digits=16, decimal_places=2, default=Decimal("300000"))
    primary_filters = models.JSONField("Первичные фильтры ГосПлана", default=default_primary_filters, blank=True, help_text="Редактируемые условия поиска; пустые поля не ограничивают выдачу.")
    window_days = models.PositiveSmallIntegerField("Окно по дате публикации, дней", default=7)
    risk_warning_days = models.PositiveSmallIntegerField("Риск: короткий срок, дней", default=14)
    risk_critical_days = models.PositiveSmallIntegerField("Риск: критический срок, дней", default=7)
    # Уровни факторов low|medium|high и дополнительные числовые пороги в _thresholds.
    # Единые значения по умолчанию — в risk_policy.
    risk_factor_levels = models.JSONField("Риск: уровни факторов", default=dict, blank=True)
    stats_target_count = models.PositiveSmallIntegerField("Прогноз снижения: похожих закупок", default=10)
    stats_min_samples = models.PositiveSmallIntegerField("Прогноз снижения: минимум для показа", default=3)
    reduction_hint_min = models.PositiveSmallIntegerField("Прогноз снижения: подсказка не меньше, %", default=5)
    reduction_hint_max = models.PositiveSmallIntegerField("Прогноз снижения: подсказка не больше, %", default=60)
    incoming_ttl_days = models.PositiveSmallIntegerField("Уборка «Входящих»: дней после окончания подачи", default=7)
    okpd2_codes = models.JSONField("Категории ОКПД2", default=list, blank=True)
    regions = models.JSONField("Регионы (коды)", default=list, blank=True)
    laws = models.JSONField("Законы о закупках", default=list, blank=True)
    sources = models.JSONField("Источники закупок", default=list, blank=True, help_text="ЕИС и ЕАТ; пустой список использует оба источника.")
    # Позиция в списке плюс-слов для run_keyword_pull — обход по кругу растянут
    # на несколько циклов сбора, курсор просто запоминает, с какого слова
    # продолжить в следующий раз.
    keyword_pull_cursor = models.PositiveIntegerField("Позиция следующего ключевого слова", default=0)
    profile_triage_enabled = models.BooleanField(
        "ИИ: проверять новые входящие по профилю", default=False,
        help_text="Gemini ставит объяснимую рекомендацию после плюс/минус-слов, но ничего не скрывает автоматически.",
    )

    class Meta:
        verbose_name = "Настройки подбора"
        verbose_name_plural = "Настройки подбора"

    def __str__(self):
        return "Настройки подбора"

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]


class TenderQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        from .history import sync_tenders
        objs = list(objs)
        with transaction.atomic(using=self.db):
            result = super().bulk_create(objs, *args, **kwargs)
            ids = [obj.pk for obj in result if obj.pk is not None]
            for obj in result:
                if obj.pk is None:
                    ids.extend(self.model.objects.using(self.db).filter(
                        law=obj.law, purchase_number=obj.purchase_number,
                    ).values_list("pk", flat=True))
            sync_tenders(ids, using=self.db)
        return result

    def update(self, **kwargs):
        from .history import sync_tenders
        with transaction.atomic(using=self.db):
            ids = list(self.values_list("pk", flat=True))
            count = super(TenderQuerySet, self.filter(pk__in=ids)).update(**kwargs)
            sync_tenders(ids, using=self.db)
        return count


class Tender(models.Model):
    """Единая карточка тендера от импорта до архива."""

    objects = TenderQuerySet.as_manager()

    class DataVersion(models.TextChoices):
        LEGACY = "legacy", "Прежнее хранение"
        CURRENT = "current", "Единые операции записи"

    data_version = models.CharField("Архитектура данных", max_length=16, choices=DataVersion.choices, default=DataVersion.CURRENT)

    def save(self, *args, **kwargs):
        from .history import sync_tenders
        using = kwargs.get("using") or self._state.db or "default"
        with transaction.atomic(using=using):
            result = super().save(*args, **kwargs)
            sync_tenders([self.pk], using=using)
        return result

    @classmethod
    def assistant_read_views(cls):
        return [{
            "id": "incoming",
            "label": "Входящие тендеры, прошедшие отбор",
            "description": "Принятые во «Входящие» карточки с учётом текущего статуса и срока. Первичный поиск и словесный отсев здесь повторно не выполняются. Это не вся история тендеров.",
        }]

    @classmethod
    def assistant_read_queryset(cls, view, _user):
        if view != "incoming":
            raise ValueError("Неизвестное бизнес-представление")
        from .services import visible_incoming_tender_queryset

        return visible_incoming_tender_queryset()

    LAW_CHOICES = (("fz44", "44-ФЗ"), ("fz223", "223-ФЗ"))
    EIS = "eis"
    EAT = "eat"
    MANUAL = "manual"
    SOURCE_CHOICES = ((EIS, "ЕИС"), (EAT, "ЕАТ «Берёзка»"), (MANUAL, "Вручную"))
    NEW = "new"
    DISMISSED = "dismissed"
    PUSHED = "pushed"
    STATUS_CHOICES = ((NEW, "Новый"), (DISMISSED, "Скрыт"), (PUSHED, "В работе"))
    UNREVIEWED = "unreviewed"
    INTERESTING = "interesting"
    REVIEW_CHOICES = ((UNREVIEWED, "Не проверен"), (INTERESTING, "В работе"))

    # Стадия сделки — отдельно от status выше (тот про «попал ли тендер в
    # работу вообще»). Раньше жила на TenderEstimate — расчёт может исчезнуть/
    # пересчитаться, а факт того, что произошло с тендером, должен остаться.
    OUTCOME_DRAFT = "draft"
    OUTCOME_PENDING = "pending"
    OUTCOME_NOT_PARTICIPATED = "not_participated"
    OUTCOME_LOST = "lost"
    OUTCOME_WON = "won"
    OUTCOME_PUBLISHED = "published"
    OUTCOME_STATUS_CHOICES = (
        (OUTCOME_DRAFT, "Черновик"),
        (OUTCOME_PENDING, "На торгах"),
        (OUTCOME_NOT_PARTICIPATED, "Не участвовали"),
        (OUTCOME_LOST, "Проигран"),
        (OUTCOME_WON, "Выигран"),
        (OUTCOME_PUBLISHED, "Итог опубликован"),
    )
    OUTCOME_AUTO = "auto"
    OUTCOME_MANUAL = "manual"
    OUTCOME_SOURCE_CHOICES = ((OUTCOME_AUTO, "Автоматически"), (OUTCOME_MANUAL, "Вручную"))

    law = models.CharField("Закон", max_length=8, choices=LAW_CHOICES, default="fz44", db_index=True)
    purchase_number = models.CharField("Номер закупки", max_length=40, db_index=True)
    source = models.CharField("Источник", max_length=12, choices=SOURCE_CHOICES, default=EIS)
    object_info = models.TextField("Наименование объекта закупки (как в ЕИС)", blank=True)
    title = models.TextField("Название", blank=True)
    max_price = models.DecimalField("НМЦК", max_digits=16, decimal_places=2, null=True, blank=True)
    currency_code = models.CharField("Валюта", max_length=8, blank=True)
    customer_inn = models.CharField("ИНН заказчика", max_length=32, blank=True)
    region = models.PositiveIntegerField("Код региона", null=True, blank=True)
    stage = models.PositiveSmallIntegerField("Этап", null=True, blank=True)
    purchase_type = models.CharField("Тип закупки", max_length=64, blank=True)
    okpd2 = models.JSONField("ОКПД2", default=list, blank=True)
    published_at = models.DateTimeField("Опубликовано", null=True, blank=True)
    collecting_finished_at = models.DateTimeField("Окончание подачи заявок", null=True, blank=True)
    eis_url = models.URLField("Ссылка на ЕИС", max_length=500, blank=True)
    raw = models.JSONField("Ответ API", default=dict, blank=True)
    notification_raw = models.JSONField("Извещение (сырое)", default=dict, blank=True)
    notification_checked_at = models.DateTimeField("Извещение загружено", null=True, blank=True)
    notification_error = models.CharField("Ошибка загрузки извещения", max_length=300, blank=True)
    clarifications_raw = models.JSONField("Разъяснения (сырые)", default=list, blank=True)
    complaints_raw = models.JSONField("Жалобы (сырые)", default=list, blank=True)
    extras_checked_at = models.DateTimeField("Разъяснения/жалобы загружены", null=True, blank=True)
    risk_assessment = models.JSONField("Оценка рисков", default=dict, blank=True)
    risk_assessment_docs = models.JSONField("Документы, использованные при оценке", default=list, blank=True)
    risk_checked_at = models.DateTimeField("Риски оценены", null=True, blank=True)
    risk_error = models.CharField("Ошибка оценки рисков", max_length=400, blank=True)
    status = models.CharField("Статус", max_length=16, choices=STATUS_CHOICES, default=NEW)
    review = models.CharField("Проверка", max_length=16, choices=REVIEW_CHOICES, default=UNREVIEWED)
    opened_at = models.DateTimeField("Открыт пользователем (впервые)", null=True, blank=True)
    first_seen_at = models.DateTimeField("Впервые найден", null=True, blank=True)
    last_pulled_at = models.DateTimeField("Последняя выгрузка", null=True, blank=True)
    kanban_visible_until = models.DateTimeField("Показывать на доске до", null=True, blank=True, help_text="Временное ручное закрепление просроченной карточки; срок подачи из ЕИС не меняется.")
    archived_at = models.DateTimeField("В архиве с", null=True, blank=True)
    archived_from_stage = models.CharField("Этап при архивировании", max_length=16, blank=True, db_index=True)
    restored_at = models.DateTimeField("Восстановлен из архива", null=True, blank=True)
    created_at = models.DateTimeField("Создан", auto_now_add=True)

    PROFILE_SIGNAL_CLEAR = "clear"
    PROFILE_SIGNAL_DOUBT = "doubt"
    PROFILE_SIGNAL_NOT_PROFILE = "not_profile"
    PROFILE_SIGNAL_CHOICES = (
        ("", "Не проверен"),
        (PROFILE_SIGNAL_CLEAR, "Похоже, по профилю"),
        (PROFILE_SIGNAL_DOUBT, "Нужно проверить"),
        (PROFILE_SIGNAL_NOT_PROFILE, "Возможно, не по профилю"),
    )
    profile_signal = models.CharField("Сигнал ИИ по профилю", max_length=16, choices=PROFILE_SIGNAL_CHOICES, blank=True)
    profile_confidence = models.DecimalField("Уверенность ИИ по профилю", max_digits=4, decimal_places=3, null=True, blank=True)
    profile_reason = models.CharField("Причина рекомендации ИИ", max_length=500, blank=True)
    profile_model = models.CharField("Модель проверки профиля", max_length=100, blank=True)
    profile_assessment = models.JSONField("Основания проверки профиля", default=dict, blank=True, help_text="Решение агента, подтверждающие фрагменты текущего извещения и версия проверки. Не изменяет ручные решения.")
    profile_checked_at = models.DateTimeField("ИИ проверил профиль", null=True, blank=True)

    outcome_status = models.CharField("Стадия сделки", max_length=16, choices=OUTCOME_STATUS_CHOICES, default=OUTCOME_DRAFT)
    market_forecast_percent = models.DecimalField("Прогноз рынка по снижению, %", max_digits=5, decimal_places=2, null=True, blank=True)
    market_forecast_sample_count = models.PositiveIntegerField("Закупок в прогнозе рынка", null=True, blank=True)
    market_forecast_at = models.DateTimeField("Прогноз рынка рассчитан", null=True, blank=True)
    contract_price = models.DecimalField("Фактическая цена контракта", max_digits=16, decimal_places=2, null=True, blank=True)
    contract_reduction_percent = models.DecimalField("Фактическое снижение, %", max_digits=5, decimal_places=2, null=True, blank=True)
    outcome_checked_at = models.DateTimeField("Итог внесён", null=True, blank=True)
    outcome_source = models.CharField("Источник итога", max_length=8, choices=OUTCOME_SOURCE_CHOICES, blank=True)
    bid_number = models.CharField("Номер нашей заявки", max_length=40, blank=True)
    bid_price = models.DecimalField("Сумма нашей заявки", max_digits=16, decimal_places=2, null=True, blank=True)
    protocol = models.JSONField("Итоговый протокол (ЕИС)", default=dict, blank=True)
    protocol_checked_at = models.DateTimeField("Протокол проверен", null=True, blank=True)
    contract_reg_num = models.CharField("Номер контракта", max_length=40, blank=True)
    contract_winner_inn = models.CharField("ИНН победителя", max_length=32, blank=True)
    contract_exe_start = models.DateField("Исполнение контракта с", null=True, blank=True)
    contract_exe_end = models.DateField("Исполнение контракта по", null=True, blank=True)
    contract_checked_at = models.DateTimeField("Контракт проверен", null=True, blank=True)
    conditions = models.JSONField("Общие условия", default=dict, blank=True)
    selected_estimate = models.ForeignKey(
        "tenders.TenderEstimate", verbose_name="Расчёт для предложения", null=True, blank=True,
        on_delete=models.PROTECT, related_name="selected_for_tenders",
    )

    def clean(self):
        super().clean()
        if self.selected_estimate_id and self.selected_estimate.tender_id != self.pk:
            raise ValidationError({"selected_estimate": "Расчёт должен принадлежать этому тендеру."})

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["law", "purchase_number"], name="uniq_tender_law_purchase_number"),
        ]
        verbose_name = "Тендер"
        verbose_name_plural = "Тендеры"

    def __str__(self):
        return f"{self.get_law_display()} {self.purchase_number}"


class Organization(models.Model):
    """Кэш карточек заказчиков по ИНН — подтягивается из отдельного эндпоинта."""

    inn = models.CharField("ИНН", max_length=32, unique=True, db_index=True)
    name = models.CharField("Название", max_length=400, blank=True)
    short_name = models.CharField("Короткое название", max_length=200, blank=True)
    city = models.CharField("Город", max_length=200, blank=True)
    region_name = models.CharField("Регион", max_length=200, blank=True)
    address = models.CharField("Адрес", max_length=400, blank=True)
    email = models.CharField("Почта", max_length=200, blank=True)
    website = models.CharField("Сайт", max_length=200, blank=True)
    checked_at = models.DateTimeField("Проверено", auto_now=True)

    class Meta:
        verbose_name = "Заказчик"
        verbose_name_plural = "Заказчики"

    def __str__(self):
        return self.name or self.inn


class DocumentPreview(models.Model):
    """Кэш разобранного документа извещения (по прямой ссылке ЕИС)."""

    url = models.URLField("Ссылка", max_length=600, db_index=True)
    filename = models.CharField("Имя файла", max_length=400, blank=True)
    kind = models.CharField("Тип", max_length=16, blank=True)
    html = models.TextField("Содержимое (HTML)", blank=True)
    error = models.CharField("Ошибка", max_length=400, blank=True)
    fetched_at = models.DateTimeField("Загружено", auto_now=True)
    content_hash = models.CharField("Отпечаток содержимого", max_length=64, blank=True)
    parser_version = models.CharField("Версия обработчика", max_length=128, blank=True)
    structure = models.JSONField("Структура документа", default=dict, blank=True)
    extraction = models.JSONField("Извлечённые сведения", default=dict, blank=True)

    class Meta:
        verbose_name = "Предпросмотр документа"
        verbose_name_plural = "Предпросмотры документов"
        constraints = [
            models.UniqueConstraint(fields=["url"], condition=models.Q(content_hash=""), name="unique_legacy_preview_url"),
            models.UniqueConstraint(fields=["url", "content_hash", "parser_version"], condition=~models.Q(content_hash=""), name="unique_preview_content_version"),
        ]

    def __str__(self):
        return self.filename or self.url


class TenderDocument(models.Model):
    tender = models.ForeignKey(Tender, verbose_name="Тендер", on_delete=models.PROTECT, related_name="document_versions")
    preview = models.ForeignKey(DocumentPreview, verbose_name="Содержимое документа", on_delete=models.PROTECT, related_name="tender_versions")
    source_key = models.CharField("Идентификатор документа у источника", max_length=600)
    is_current = models.BooleanField("Текущая версия", default=True)
    assignments = models.JSONField("Назначения сведений", default=list, blank=True)
    last_error = models.TextField("Последняя ошибка получения", blank=True)
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Версия документа тендера"
        verbose_name_plural = "Версии документов тендера"
        constraints = [
            models.UniqueConstraint(fields=["tender", "source_key", "preview"], name="unique_tender_document_version"),
            models.UniqueConstraint(fields=["tender", "source_key"], condition=models.Q(is_current=True), name="unique_current_tender_document"),
        ]

    def clean(self):
        super().clean()
        from tenders.models import CalculationComponent, TenderCommercialItem, TenderSourceItem

        if not isinstance(self.assignments, list):
            raise ValidationError({"assignments": "Назначения должны быть списком."})
        extraction = self.preview.extraction if self.preview_id else {}
        if not isinstance(extraction, dict):
            raise ValidationError({"assignments": "Неверный формат извлечения документа."})
        facts = extraction.get("facts", {})
        if not isinstance(facts, dict):
            raise ValidationError({"assignments": "Неверный формат сведений документа."})
        item_ids, component_ids, source_ids = set(), set(), set()
        for row in self.assignments:
            if isinstance(row, dict) and 'fragment_id' in row:
                fragments = self.preview.structure.get('fragments', {})
                if not isinstance(row['fragment_id'], str) or row['fragment_id'] not in fragments:
                    raise ValidationError({'assignments': 'Неизвестный фрагмент документа.'})
                refs = row.get('source_ids')
                if not isinstance(refs, list) or any(type(pk) is not int or pk <= 0 for pk in refs):
                    raise ValidationError({'assignments': 'Неверные исходные позиции документа.'})
                from tenders.source_memory import validate_reading
                try:
                    validate_reading([{**row, 'id': row['fragment_id']}], [{'id': row['fragment_id']}], set(refs))
                except ValueError as exc:
                    raise ValidationError({'assignments': str(exc)}) from exc
                source_ids.update(refs)
                continue
            if not isinstance(row, dict) or not isinstance(row.get("fact_key"), str) or row["fact_key"] not in facts:
                raise ValidationError({"assignments": "Неизвестное сведение документа."})
            scope, target = row.get("scope"), row.get("target_id")
            if scope in {"item", "component"}:
                if type(target) is not int or target <= 0:
                    raise ValidationError({"assignments": "Не указан адресат сведения."})
                (item_ids if scope == "item" else component_ids).add(target)
            elif scope == "tender":
                if target is not None:
                    raise ValidationError({"assignments": "Общее сведение не имеет товарного адресата."})
            elif scope == "unassigned":
                if target is not None or not isinstance(row.get("reason"), str) or not row["reason"].strip():
                    raise ValidationError({"assignments": "Для неясной привязки требуется причина."})
            else:
                raise ValidationError({"assignments": "Неизвестная область назначения."})
        using = self._state.db or DEFAULT_DB_ALIAS
        if TenderSourceItem.objects.using(using).filter(tender_id=self.tender_id, pk__in=source_ids).count() != len(source_ids):
            raise ValidationError({'assignments': 'Исходные позиции должны принадлежать этому тендеру.'})
        if (TenderCommercialItem.objects.using(using).filter(tender_id=self.tender_id, pk__in=item_ids).count() != len(item_ids)
                or CalculationComponent.objects.using(using).filter(commercial_item__tender_id=self.tender_id, pk__in=component_ids).count() != len(component_ids)):
            raise ValidationError({"assignments": "Адресат должен принадлежать этому тендеру."})


class ContractStatQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from .history import sync_contract_stat
        if set(kwargs) == {"history_id"}:
            return super().update(**kwargs)
        with transaction.atomic(using=self.db):
            ids = list(self.values_list("pk", flat=True))
            count = super(ContractStatQuerySet, self.filter(pk__in=ids)).update(**kwargs)
            for stat in self.model.objects.using(self.db).filter(pk__in=ids, own_funnel=True).iterator():
                sync_contract_stat(stat, using=self.db)
        return count


class ContractStat(models.Model):
    """Одна завершённая закупка: начальная цена, итог контракта, снижение.

    Наполняется фоновым сборщиком из реестра контрактов + карточек закупок.
    Используется для оценки предполагаемого снижения по похожим тендерам.
    """

    objects = ContractStatQuerySet.as_manager()

    history = models.ForeignKey(
        "TenderHistory", verbose_name="Единая история тендера", null=True, blank=True,
        on_delete=models.CASCADE, related_name="compatible_contract_stats",
        help_text="Связь статистики своей воронки с канонической историей; общерыночные записи не привязаны.",
    )
    law = models.CharField("Закон", max_length=8, default="fz44", db_index=True)
    purchase_number = models.CharField("Номер закупки", max_length=40, db_index=True)
    contract_reg_num = models.CharField("Номер контракта", max_length=40, blank=True, db_index=True)
    shared_purchase = models.BooleanField("Совместная / многолотовая закупка", default=False, db_index=True)
    category = models.CharField("Категория (группа ОКПД2)", max_length=12, blank=True, db_index=True)
    okpd2 = models.JSONField("Коды ОКПД2", default=list, blank=True)
    ktru = models.JSONField("Коды КТРУ", default=list, blank=True)
    region = models.PositiveIntegerField("Код региона", null=True, blank=True, db_index=True)
    subject = models.TextField("Предмет контракта", blank=True)
    customer_inn = models.CharField("ИНН заказчика", max_length=32, blank=True, db_index=True)
    nmck = models.DecimalField("Начальная цена (НМЦК)", max_digits=16, decimal_places=2, null=True, blank=True)
    final_price = models.DecimalField("Итоговая цена контракта", max_digits=16, decimal_places=2, null=True, blank=True)
    discount_pct = models.DecimalField("Снижение, %", max_digits=5, decimal_places=1, null=True, blank=True, db_index=True)
    participants_count = models.PositiveSmallIntegerField("Участников", null=True, blank=True)
    winner_inn = models.CharField("ИНН победителя", max_length=32, blank=True)
    is_ours = models.BooleanField("Наш тендер", default=False)
    own_funnel = models.BooleanField(
        "Из своей воронки", default=False, db_index=True,
        help_text="Пришло из наших Входящих/Архива, а не из общего скана рынка по категориям.",
    )
    forecast_included = models.BooleanField("Учитывать в прогнозе", default=True, db_index=True)
    contract_date = models.DateField("Дата контракта", null=True, blank=True, db_index=True)
    nmck_checked = models.BooleanField("Начальная цена добрана", default=False, db_index=True)
    collected_at = models.DateTimeField("Собрано", auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["law", "contract_reg_num"], name="uniq_stat_law_reg"),
        ]
        ordering = ["-contract_date", "-collected_at"]
        verbose_name = "Статистика по контракту"
        verbose_name_plural = "Статистика по контрактам"

    def __str__(self):
        return f"{self.purchase_number} — {self.discount_pct or '?'}%"

    def save(self, *args, **kwargs):
        from .history import sync_contract_stat
        using = kwargs.get("using") or self._state.db or "default"
        with transaction.atomic(using=using):
            result = super().save(*args, **kwargs)
            sync_contract_stat(self, using=using)
        return result


class StatsRun(models.Model):
    started_at = models.DateTimeField("Начало")
    finished_at = models.DateTimeField("Конец", null=True, blank=True)
    params = models.JSONField("Параметры", default=dict, blank=True)
    requests_made = models.PositiveIntegerField("Запросов к API", default=0)
    contracts_seen = models.PositiveIntegerField("Контрактов просмотрено", default=0)
    created_count = models.PositiveIntegerField("Новых строк", default=0)
    filled_count = models.PositiveIntegerField("Добрано начальных цен", default=0)
    duration_seconds = models.FloatField("Длительность, сек", default=0.0)
    ok = models.BooleanField("Успех", default=False)
    error = models.TextField("Ошибка", blank=True)

    class Meta:
        ordering = ["-started_at"]
        verbose_name = "Сбор статистики"
        verbose_name_plural = "Сборы статистики"

    def __str__(self):
        return f"{self.started_at:%d.%m.%Y %H:%M} — +{self.created_count}"


class DiscoveryCursor(models.Model):
    query_key = models.CharField("Отпечаток первичного фильтра", max_length=64, unique=True)
    through_at = models.DateTimeField("Подтверждённая граница обновления источника")

    class Meta:
        verbose_name = "Курсор первичного сбора"
        verbose_name_plural = "Курсоры первичного сбора"


class PullRun(models.Model):
    started_at = models.DateTimeField("Начало")
    finished_at = models.DateTimeField("Конец", null=True, blank=True)
    params = models.JSONField("Параметры запроса", default=dict, blank=True)
    requests_made = models.PositiveIntegerField("Запросов к API", default=0)
    records_received = models.PositiveIntegerField("Получено записей", default=0)
    created_count = models.PositiveIntegerField("Новых", default=0)
    updated_count = models.PositiveIntegerField("Обновлено", default=0)
    duration_seconds = models.FloatField("Длительность, сек", default=0.0)
    ok = models.BooleanField("Успех", default=False)
    error = models.TextField("Ошибка", blank=True)

    class Meta:
        ordering = ["-started_at"]
        verbose_name = "Выгрузка"
        verbose_name_plural = "Выгрузки"

    def __str__(self):
        return f"{self.started_at:%d.%m.%Y %H:%M} — {self.records_received} записей"


class TenderHistory(models.Model):
    """Компактная история; расширяет прежнюю физическую таблицу IncomingTrace."""

    UNKNOWN = "unknown"
    SOURCE_CHOICES = ((UNKNOWN, "Источник не сохранился"), *Tender.SOURCE_CHOICES)
    DECISION_SOURCES = (("", "Не зафиксировано"), ("auto", "Автоматически"), ("manual", "Вручную"))
    REASONS = (("", "Не зафиксирована"), ("minus_words", "Минус-слова"),
               ("plus_combination", "Не выполнено сочетание плюс-слов"),
               ("not_profile", "Подтверждено: не наш профиль"),
               ("expired", "Истёк срок подачи"), ("other", "Другая причина"))

    source = models.CharField("Источник", max_length=12, choices=SOURCE_CHOICES, default=UNKNOWN)
    tender = models.OneToOneField(
        Tender, verbose_name="Рабочая карточка", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="history_record",
    )

    law = models.CharField("Закон", max_length=8, default="fz44")
    purchase_number = models.CharField("Номер закупки", max_length=40)
    title = models.TextField("Название", blank=True)
    okpd2 = models.JSONField("ОКПД2", default=list, blank=True)
    max_price = models.DecimalField("НМЦК", max_digits=16, decimal_places=2, null=True, blank=True)
    plus_hits = models.JSONField("Сработавшие плюс-слова", default=list, blank=True)
    minus_hits = models.JSONField("Сработавшие минус-слова", default=list, blank=True)
    rule_version = models.CharField("Версия правил отбора", max_length=64, blank=True)
    filter_snapshot = models.JSONField("Применённые правила отбора", default=dict, blank=True)
    filtered_out = models.BooleanField("Скрыт словами", null=True, default=None,
                                      help_text="Пусто — решение отбора ещё не зафиксировано; не означает, что тендер прошёл фильтр.")
    was_opened = models.BooleanField("Открывали", default=False)
    reason_code = models.CharField("Причина исключения", max_length=32, choices=REASONS, blank=True)
    reason_text = models.TextField("Пояснение причины", blank=True)
    decision_source = models.CharField("Кто принял решение", max_length=8, choices=DECISION_SOURCES, blank=True)
    decision_at = models.DateTimeField("Решение принято", null=True, blank=True)
    decision_by = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name="Автор решения", null=True,
                                    blank=True, on_delete=models.SET_NULL, related_name="tender_history_decisions")
    customer_inn = models.CharField("ИНН заказчика", max_length=32, blank=True)
    currency_code = models.CharField("Валюта", max_length=8, blank=True)
    region = models.PositiveIntegerField("Регион", null=True, blank=True)
    stage = models.PositiveSmallIntegerField("Этап закупки у источника", null=True, blank=True)
    purchase_type = models.CharField("Способ закупки", max_length=64, blank=True)
    source_url = models.URLField("Ссылка на источник", max_length=500, blank=True)
    published_at = models.DateTimeField("Опубликован", null=True, blank=True)
    collecting_finished_at = models.DateTimeField("Окончание подачи", null=True, blank=True)
    first_seen_at = models.DateTimeField("Впервые получен", null=True, blank=True)
    last_seen_at = models.DateTimeField("Последнее получение", null=True, blank=True)
    status = models.CharField("Статус карточки", max_length=16, choices=Tender.STATUS_CHOICES, blank=True)
    review = models.CharField("Состояние рассмотрения", max_length=16, choices=Tender.REVIEW_CHOICES, blank=True, default=Tender.UNREVIEWED)
    archived_at = models.DateTimeField("Архивирован", null=True, blank=True)
    archived_from_stage = models.CharField("Откуда исключён", max_length=16, blank=True, db_index=True)
    outcome_status = models.CharField("Результат", max_length=16, choices=Tender.OUTCOME_STATUS_CHOICES, blank=True)
    bid_number = models.CharField("Номер нашей заявки", max_length=40, blank=True)
    bid_price = models.DecimalField("Наша цена", max_digits=16, decimal_places=2, null=True, blank=True)
    our_place = models.PositiveIntegerField("Наше место", null=True, blank=True)
    participants_count = models.PositiveIntegerField("Количество участников", null=True, blank=True)
    final_price = models.DecimalField("Итоговая цена", max_digits=16, decimal_places=2, null=True, blank=True)
    discount_pct = models.DecimalField("Фактическое снижение, %", max_digits=5, decimal_places=2, null=True, blank=True)
    contract_reg_num = models.CharField("Номер контракта", max_length=40, blank=True)
    winner_inn = models.CharField("ИНН победителя", max_length=32, blank=True)
    contract_date = models.DateField("Дата контракта", null=True, blank=True)
    outcome_source = models.CharField("Источник результата", max_length=8, choices=Tender.OUTCOME_SOURCE_CHOICES, blank=True)
    outcome_checked_at = models.DateTimeField("Результат получен", null=True, blank=True)
    forecast_percent = models.DecimalField("Сохранённый прогноз снижения, %", max_digits=5, decimal_places=2, null=True, blank=True)
    forecast_sample_count = models.PositiveIntegerField("Размер выборки прогноза", null=True, blank=True)
    forecast_at = models.DateTimeField("Дата прогноза", null=True, blank=True)
    forecast_included = models.BooleanField("Учитывать в прогнозе", default=True)
    category = models.CharField("Категория статистики", max_length=12, blank=True)
    shared_purchase = models.BooleanField("Совместная закупка", default=False)
    own_funnel = models.BooleanField("Получен нашей воронкой", default=True)
    participation_snapshot = models.JSONField("Экономика перед торгами", default=dict, blank=True)
    completion_snapshot = models.JSONField("Экономика при завершении", default=dict, blank=True)
    result_comment = models.TextField("Комментарий к результату", blank=True)
    legacy_data = models.JSONField("Сведения перенесённых старых записей", default=dict, blank=True,
                                  help_text="Исходные текстовые факты для проверки переноса, включая дубли старых следов и контрактов.")
    purged_at = models.DateTimeField("Запись истории создана", auto_now_add=True)
    updated_at = models.DateTimeField("История обновлена", default=timezone.now, editable=False)

    # Compact direct-EIS search index. Never retains raw XML or attachments.
    eis_index = models.JSONField("Индекс ЕИС", default=dict, blank=True)
    eis_observed_at = models.DateTimeField("Дата наблюдения в ЕИС", null=True, blank=True, db_index=True)

    class Meta:
        db_table = "tender_selection_incomingtrace"
        constraints = [models.UniqueConstraint(fields=["source", "law", "purchase_number"], name="uniq_tender_history_identity")]
        indexes = [models.Index(fields=["archived_at", "source"], name="tender_history_archive_idx")]
        verbose_name = "История тендера"
        verbose_name_plural = "История тендеров"

    @classmethod
    def assistant_read_annotations(cls):
        """Rank saved complete economics, not guessed prices or incomplete costs."""
        from django.db.models import Case, Value, When
        from django.db.models.fields.json import KeyTextTransform
        from django.db.models.functions import Cast

        result = {}
        for snapshot, prefix, label in (
            ("participation_snapshot", "planned", "Перед торгами"),
            ("completion_snapshot", "completed", "При завершении"),
        ):
            for key, unit in (("profit", "чистая прибыль, ₽"), ("roi", "ROI, %")):
                field = models.DecimalField(f"{label}: {unit}", max_digits=24, decimal_places=4, null=True)
                result[f"{prefix}_{key}"] = Case(
                    When(**{f"{snapshot}__complete": True,
                            f"{snapshot}__{key}__regex": r"^-?[0-9]{1,20}(\.[0-9]{1,4})?$"},
                         then=Cast(KeyTextTransform(key, snapshot), field)),
                    default=Value(None), output_field=field,
                )
        return result

    def __str__(self):
        return self.purchase_number


# Совместимость существующего кода; это тот же класс и та же физическая таблица.
IncomingTrace = TenderHistory


class TenderDismissalFeedback(models.Model):
    """Подтверждённая причина скрытия из «Входящих».

    Записи не перезаписываются: повторный отказ после восстановления остаётся
    отдельным фактом для аудита и последующей проверки качества отбора.
    """

    NOT_PROFILE = "not_profile"
    OTHER = "other"
    REASON_CHOICES = ((NOT_PROFILE, "Не по профилю"), (OTHER, "Другая причина"))

    tender = models.ForeignKey(Tender, on_delete=models.CASCADE, related_name="dismissal_feedback")
    reason = models.CharField("Причина", max_length=16, choices=REASON_CHOICES)
    created_at = models.DateTimeField("Когда отмечено", auto_now_add=True)

    def save(self, *args, **kwargs):
        from .history import sync_feedback
        using = kwargs.get("using") or self._state.db or "default"
        with transaction.atomic(using=using):
            result = super().save(*args, **kwargs)
            sync_feedback(self, using=using)
        return result

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "Причина скрытия входящего"
        verbose_name_plural = "Причины скрытия входящих"


class WordAudit(models.Model):
    """Один запуск AI-аудита плюс/минус-слов: предложения ИИ с посчитанными бэкендом последствиями."""

    created_at = models.DateTimeField("Запущен", auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    model = models.CharField("Модель", max_length=80, blank=True)
    input_counts = models.JSONField("Сколько примеров отправлено", default=dict, blank=True)
    result = models.JSONField("Предложения", default=dict, blank=True)
    spend_rub = models.DecimalField("Стоимость, ₽", max_digits=8, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "AI-аудит слов"
        verbose_name_plural = "AI-аудиты слов"


class EisIntakeSettings(models.Model):
    """TEST direct source settings, isolated from legacy provider configuration."""
    scope = models.JSONField(default=dict, blank=True)
    rules = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=False)
    started_at = models.DateTimeField(null=True, blank=True)
    controller = models.JSONField(default=dict, blank=True)

    @classmethod
    def load(cls):
        from .eis_intake_rules import default_scope, default_rules
        return cls.objects.get_or_create(pk=1, defaults={"scope": default_scope(), "rules": default_rules()})[0]


class EisWordPreset(models.Model):
    name = models.CharField(max_length=150, unique=True)
    words = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)


class EisCollectionCell(models.Model):
    """Durable provider work queue (legacy physical name retained)."""
    source = models.CharField(max_length=12, default="eis", db_default="eis", db_index=True)
    window_start = models.DateTimeField(db_index=True)
    period = models.CharField(max_length=4, default="hour")
    region = models.CharField(max_length=2)
    document_type = models.CharField(max_length=40)
    state = models.CharField(max_length=16, default="pending", db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    retry_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    stats = models.JSONField(default=dict)
    error = models.CharField(max_length=160, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "window_start", "period", "region", "document_type"], name="intake_unique_collection_cell")]


class EisRequestReceipt(models.Model):
    """Shared rolling request accounting, separated by provider."""
    source = models.CharField(max_length=12, default="eis", db_default="eis", db_index=True)
    at = models.DateTimeField(db_index=True)
    kind = models.CharField(max_length=24)
