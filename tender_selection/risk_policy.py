"""Single risk policy: settings + extracted facts, never guesses from narrative."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

_RANK = {"low": 0, "unknown": 1, "medium": 2, "high": 3}
DEFAULT_FACTOR_LEVELS = {
    "samples_required": "medium", "samples_impossible": "high",
    "national_confirmation": "medium", "national_blocked": "high",
    "delivery_requests": "medium", "delivery_open_ended": "high",
    "samples_none": "low", "national_none": "low", "national_advantage": "low",
    "delivery_one_time": "low", "penalties_standard": "low", "penalties_enhanced": "medium",
}
# Additional values in the existing FilterSettings.risk_factor_levels JSON.
# Keep the two established contract-day columns as the sole source for those thresholds.
RISK_THRESHOLD_FIELDS = (
    ("batch_critical_days", "Критический срок заявки, кал. дн.", 3, 1, 365),
    ("batch_warning_days", "Короткий срок заявки, кал. дн.", 7, 1, 365),
    ("application_low_max", "Обеспечение заявки: верхняя граница низкого, %", 1, 0, 100),
    ("application_medium_max", "Обеспечение заявки: верхняя граница среднего, %", 3, 0, 100),
    ("contract_low_max", "Обеспечение контракта: верхняя граница низкого, %", 10, 0, 100),
    ("contract_medium_max", "Обеспечение контракта: верхняя граница среднего, %", 25, 0, 100),
)
THRESHOLD_PAIRS = (("batch_critical_days", "batch_warning_days"),
                   ("application_low_max", "application_medium_max"),
                   ("contract_low_max", "contract_medium_max"))
CATEGORIES = ("national", "deadlines", "delivery", "security", "samples", "penalties")


def risk_thresholds(levels=None):
    saved = (levels or {}).get("_thresholds") or {}
    if not isinstance(saved, dict):
        saved = {}
    defaults = {key: default for key, _, default, _, _ in RISK_THRESHOLD_FIELDS}
    result = dict(defaults)
    for key, _, default, lo, hi in RISK_THRESHOLD_FIELDS:
        raw = saved.get(key, default)
        if type(raw) is int and lo <= raw <= hi:
            result[key] = raw
    for lo, hi in THRESHOLD_PAIRS:
        if result[lo] >= result[hi]:
            result[lo], result[hi] = defaults[lo], defaults[hi]
    return result


def maximum_risk(levels):
    return max(levels, key=lambda value: _RANK.get(value, 1), default="unknown")


def percentage(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value).strip().replace(",", "."))
        return parsed if parsed.is_finite() and 0 <= parsed <= 100 else None
    except (InvalidOperation, ValueError):
        return None


def classify_risk(facts: dict | None, *, warning_days: int = 14, critical_days: int = 7, levels: dict | None = None) -> dict:
    facts = facts or {}
    thresholds = risk_thresholds(levels)
    level_of = {key: value for key, value in DEFAULT_FACTOR_LEVELS.items()}
    for key in level_of:
        if (levels or {}).get(key) in {"low", "medium", "high"}:
            level_of[key] = levels[key]
    sufficient = str(facts.get("documents_sufficient")).lower() == "true"
    factors = []
    categories = dict.fromkeys(CATEGORIES, "unknown")
    sublevels = {}

    def add(level, code, text):
        factors.append({"level": level, "code": code, "text": text})

    def days(value, critical, warning, code, label):
        if not sufficient or type(value) is not int or value < 0:
            return "unknown"
        level = "high" if value <= critical else "medium" if value <= warning else "low"
        if level != "low":
            add(level, code, f"{label} {value} дн. — " + ("критически короткий." if level == "high" else "короткий."))
        return level

    def choice(value, mapping, code):
        if not sufficient or not isinstance(value, str) or value not in mapping:
            return "unknown"
        key, text = mapping[value]
        level = level_of[key]
        # Preserve explicit existing condition factors, even when configured low.
        if level != "low" or key in {"samples_required", "samples_impossible", "national_confirmation",
                                      "national_blocked", "delivery_requests", "delivery_open_ended"}:
            add(level, code, text)
        return level

    sublevels["execution"] = days(facts.get("execution_days"), critical_days, warning_days,
                                  "short_deadline", "Срок исполнения всего контракта")
    sublevels["batch"] = days(facts.get("batch_days"), thresholds["batch_critical_days"],
                              thresholds["batch_warning_days"], "short_batch", "Срок поставки по одной заявке")
    deadline_levels = [sublevels["execution"]]
    if facts.get("delivery_mode") in ("requests_with_end", "requests_open_ended") or facts.get("batch_days") is not None:
        deadline_levels.append(sublevels["batch"])
    categories["deadlines"] = maximum_risk(deadline_levels)
    categories["national"] = choice(facts.get("national_regime"), {
        "blocked": ("national_blocked", "Нацрежим требует недоступного обязательного подтверждения."),
        "confirmation_required": ("national_confirmation", "Нацрежим требует подтвердить происхождение товара."),
        "none": ("national_none", "Специальные требования не установлены."),
        "advantage": ("national_advantage", "Преимущество товара российского происхождения."),
    }, "national_regime")
    categories["samples"] = choice(facts.get("samples"), {
        "impossible_deadline": ("samples_impossible", "Образцы нужны в нереальный срок."),
        "required": ("samples_required", "Требуются образцы или испытания."),
        "none": ("samples_none", "Образцы не требуются."),
    }, "samples")
    categories["delivery"] = choice(facts.get("delivery_mode"), {
        "requests_open_ended": ("delivery_open_ended", "Поставка по заявкам без ясного общего срока или объёма."),
        "requests_with_end": ("delivery_requests", "Поставка по заявкам заказчика."),
        "one_time": ("delivery_one_time", "Разовая поставка."),
    }, "delivery_by_requests")
    categories["penalties"] = choice(facts.get("penalties_type"), {
        "standard": ("penalties_standard", "Стандартные условия ответственности."),
        "enhanced": ("penalties_enhanced", "Дополнительные или повышенные обязательства по ответственности."),
    }, "penalties")
    for kind, label in (("application", "Обеспечение заявки"), ("contract", "Обеспечение контракта")):
        value = percentage(facts.get(kind + "_security_percent"))
        level = "unknown"
        if value is not None:
            level = ("low" if value <= thresholds[kind + "_low_max"] else
                     "medium" if value <= thresholds[kind + "_medium_max"] else "high")
            if level != "low":
                add(level, kind + "_security", f"{label}: {value.normalize():f}% по подтверждённым сведениям.")
            elif not sufficient:
                level = "unknown"
        sublevels[kind + "_security"] = level
    categories["security"] = maximum_risk([sublevels["application_security"], sublevels["contract_security"]])
    return {"risk_level": maximum_risk(categories.values()), "risk_factors": factors,
            "risk_categories": categories, "risk_sublevels": sublevels}
