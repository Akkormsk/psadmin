from decimal import Decimal, InvalidOperation
import re

from django import template

register = template.Library()

NBSP = "\N{NO-BREAK SPACE}"  # число не переносится по разрядам
NARROW_NBSP = "\N{NARROW NO-BREAK SPACE}"


@register.simple_tag
def route_price_sources():
    """Presentation labels from the existing supplier price-source registry."""
    from tenders.models import StageCounterpartyLink
    return {'labels': dict(StageCounterpartyLink.PRICE_SOURCE_CHOICES),
            'catalog': StageCounterpartyLink.SOURCE_CATALOG_API}


def _to_float(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError, InvalidOperation):
        return None


def _grouped(number) -> str:
    return f"{round(number):,}".replace(",", NBSP)


@register.filter
def rub(value):
    """Сумма полностью, разряды через неразрывный пробел: 23 966 770 ₽."""
    number = _to_float(value)
    if number is None:
        return "—"
    return f"{_grouped(number)}{NBSP}\N{RUBLE SIGN}"


@register.filter
def rub_full(value):
    """То же, что rub — для title-подсказки при наведении."""
    number = _to_float(value)
    return f"{_grouped(number)} \N{RUBLE SIGN}" if number is not None else ""


@register.filter
def group_number(value):
    """Разделяет разряды узким неразрывным пробелом, сохраняя дробную часть."""
    text = str(value)
    separator_at = next((index for index, char in enumerate(text) if char in ".,"), len(text))
    integer, fraction = text[:separator_at], text[separator_at:]
    return re.sub(r"(?<=\d)(?=(?:\d{3})+$)", NARROW_NBSP, integer) + fraction


@register.filter
def rub_precise(value):
    """Source comparisons retain kopecks instead of rounding the quoted unit price."""
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return "—"
        return group_number(format(number.quantize(Decimal("0.01")), ".2f").replace(".", ",")) + NBSP + "₽"
    except (InvalidOperation, ValueError, TypeError):
        return "—"


@register.filter
def friendly_unit(value):
    from tenders.units import display_unit
    return display_unit(value)


@register.simple_tag
def risk_panel(risk):
    """Group saved facts and policy factors for display only; never classify risks."""
    risk = risk or {}
    facts = risk.get("risk_facts") or {}
    qualified = bool(risk.get("stale") or risk.get("preliminary") or risk.get("degraded"))
    labels = {"high": "Высокий", "medium": "Средний", "low": "Низкий",
              "unknown": "Неизвестно"}
    level = risk.get("risk_level")
    if level not in labels or risk.get("stale") or (level == "low" and (
            qualified or str(facts.get("documents_sufficient")).lower() != "true")):
        level = "unknown"
    rank = {"high": 0, "medium": 1, "unknown": 2, "low": 3}

    def normalized(factor):
        value = factor.get("level")
        if value not in labels or risk.get("stale") or (value == "low" and qualified):
            value = "unknown"
        return {**factor, "level": value, "label": labels[value]}

    factors = sorted((normalized(f) for f in (risk.get("risk_factors") or [])),
                     key=lambda f: rank[f["level"]])
    deadline = risk.get("execution_deadline") or {}
    batch = facts.get("batch_days")
    date = deadline.get("date")
    deadline_value = f"До {date}" if date else None
    batch_value = f"{batch} кал. дн. на заявку" if batch is not None else None
    execution = facts.get("execution_days")
    execution_value = f"{execution} кал. дн." if type(execution) is int and execution >= 0 else None
    schedule = " · ".join(v for v in (deadline_value, execution_value, batch_value) if v)
    def security_value(kind):
        percent = facts.get(kind + "_security_percent")
        return f"{percent}%" if percent is not None else None
    application_percent = security_value("application")
    contract_percent = security_value("contract")
    delivery_labels = {"one_time": "Разовая поставка", "requests_with_end": "По заявкам",
                       "requests_open_ended": "По заявкам без ясного срока или объёма"}
    national_labels = {"blocked": "Запрет", "confirmation_required": "Подтверждение происхождения"}
    samples_labels = {"none": "Не требуются", "required": "Требуются образцы",
                      "impossible_deadline": "Критический срок образцов"}

    def row(key, title, value, details, codes=(), prefix=None):
        matching = [f for f in factors if f.get("code") in codes or (
            prefix and str(f.get("code", "")).startswith(prefix))]
        category = (risk.get("risk_categories") or {}).get(key)
        status = category if category in labels else matching[0]["level"] if matching else "unknown"
        if risk.get("stale"):
            status = "unknown"
        label = labels[status] if status != "unknown" else "Нет данных" if category is not None else "Нет оценки"
        return {"key": key, "title": title, "value": value or "Нет данных",
                "details": [(name, text or "Нет данных") for name, text in details],
                "level": status, "label": label}

    rows = [
        row("national", "Национальный режим",
            national_labels.get(facts.get("national_regime")) or risk.get("national_regime"),
            [("Требования", risk.get("national_regime"))],
            ("national_regime",), "item_1875_"),
        row("deadlines", "Сроки исполнения", schedule,
            [("Срок контракта", deadline_value), ("Срок исполнения, календарных дней", execution_value), ("Оценка срока", deadline.get("assessment"))]
            + ([("Срок одной заявки", batch_value)] if batch is not None else []),
            ("short_deadline", "short_batch")),
        row("delivery", "Условия поставки",
            delivery_labels.get(facts.get("delivery_mode")) or risk.get("delivery_mode"),
            [("Порядок поставки", risk.get("delivery_mode"))], ("delivery_by_requests",)),
        row("security", "Обеспечение",
            " · ".join(label + " " + value for label, value in (
                ("Заявка", application_percent), ("Контракт", contract_percent)) if value)
            or ("Условия в раскрытии" if risk.get("application_security") or risk.get("contract_security") else None),
            [("Обеспечение заявки, %", application_percent),
             ("Условия обеспечения заявки", risk.get("application_security")),
             ("Обеспечение контракта, %", contract_percent),
             ("Условия обеспечения контракта", risk.get("contract_security")),
             ("Освобождение по ст. 96 44-ФЗ", risk.get("security_exemption"))]),
        row("samples", "Образцы", samples_labels.get(facts.get("samples")) or risk.get("sample_requirements"),
            [("Требования к образцам", risk.get("sample_requirements") or ("Не требуются" if facts.get("samples") == "none" else None))], ("samples",)),
        row("penalties", "Пени и штрафы", {"standard": "Стандартные", "enhanced": "Повышенные / дополнительные"}.get(facts.get("penalties_type")) or ("Условия в раскрытии" if risk.get("penalties") else None),
            [("Ответственность по контракту", risk.get("penalties"))]),
    ]
    attention = [factor for factor in factors if factor["level"] != "low"]
    return {"level": level, "label": labels[level], "factors": attention, "rows": rows,
            "attention_count": sum(row["level"] in {"medium", "high"} for row in rows),
            "unknown_count": sum(row["level"] == "unknown" for row in rows)}


@register.simple_tag
def route_process_choices():
    from tenders.models import ProcessDefinition
    return ProcessDefinition.objects.filter(is_active=True).order_by('name', 'pk').values('pk', 'name')
