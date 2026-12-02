"""Оценка рисков тендера по вложенным документам: обязательный чек-лист (срок
исполнения, обеспечение заявки/контракта, освобождение по ст.96 44-ФЗ, штрафы,
национальный режим, требования к образцам) + свободный текст с общим выводом.

Запускается при синхронизации нового подходящего тендера или при открытии карточки
(см. services.risk_assessment_for). Результат кэшируется на Tender.

Проверено вживую 16.09.2026 на реальных документах (не мок): полный текст двух
документов (~130к символов, «Описание объекта закупки» + «Проект контракта») —
модель openai/gpt-4.1-mini, ~31к токенов, ~1,85 ₽ за прогон. Извлекла конкретные
цифры пени/штрафов из текста контракта, которых в структурных данных извещения
просто нет — ради этого и городим (см. docs/risk_assessment_findings.md).
"""
from __future__ import annotations

import os
import re

MODEL = os.getenv("RISK_ASSESSMENT_MODEL", "gemini/gemini-3.1-flash-lite")
MAX_CONTEXT_CHARS = 150_000  # с запасом выше реально протестированных ~130к символов
MAX_DOCUMENTS = 2  # ровно контракт + ООЗ/ТЗ — больше не читаем, это основные носители риска

# Ключевые слова в docKindInfo/имени файла. Две группы — контракт и описание/ТЗ
# (у закупки обычно есть один документ из каждой, не оба сразу из одной).
# "Требования к содержанию/составу заявки" сознательно не читаем — там нет ни
# штрафов, ни сроков, ни условий обеспечения, а лишний документ — это лишние
# десятки секунд похода за ним на ЕИС.
_RELEVANT_KIND_PATTERNS = [
    re.compile(r"проект\s*контракт", re.I),
    re.compile(r"описани[ея]\s*объект|техническ\w*\s*задани", re.I),
]
_SKIP_EXT = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".rar", ".7z")
# ЕИС часто отдаёт сам .docx/.xlsx обёрнутым в .zip (например "Проект контракта.docx.zip") —
# это не архив-мусор, а тот же документ; распаковку уже умеет services.documents_html.
_ARCHIVE_DOC_EXT = (".docx", ".xlsx", ".doc")


class RiskAssessmentError(RuntimeError):
    pass


def select_documents(documents: list[dict]) -> list[dict]:
    """Ровно по одному документу из каждой группы _RELEVANT_KIND_PATTERNS (контракт,
    описание/ТЗ) — не картинки и не обоснование цены."""
    def priority(doc):
        name = (doc.get("name") or "").lower()
        haystack = f"{(doc.get('kind') or '').lower()} {name}"
        if name.endswith(_SKIP_EXT):
            return None
        if name.endswith(".zip") and not name.removesuffix(".zip").endswith(_ARCHIVE_DOC_EXT):
            return None
        for i, pattern in enumerate(_RELEVANT_KIND_PATTERNS):
            if pattern.search(haystack):
                return i
        return None

    picked = {}
    for doc in documents:
        i = priority(doc)
        if i is not None and i not in picked:
            picked[i] = doc
    return [picked[i] for i in sorted(picked)]


def _card_summary(card: dict) -> str:
    """Компактная сводка из уже разобранного извещения — числа отсюда надёжнее,
    чем выковыривать их заново из прозы контракта (хотя модель туда тоже заглянет)."""
    lines = []
    customer = (card or {}).get("customer") or {}
    if customer.get("name"):
        lines.append(f"Заказчик: {customer['name']}")
    dates = (card or {}).get("dates") or {}
    for key, label in [
        ("collect_end", "Окончание приёма заявок"), ("bidding", "Аукцион"),
        ("execution_end", "Срок исполнения контракта (по извещению)"),
    ]:
        if dates.get(key):
            lines.append(f"{label}: {dates[key]}")
    money = (card or {}).get("money") or {}
    for key, label in [
        ("max_price", "НМЦК"), ("app_guarantee_amount", "Обеспечение заявки, сумма"),
        ("app_guarantee_part", "Обеспечение заявки, %"), ("contract_guarantee_part", "Обеспечение контракта, %"),
    ]:
        if money.get(key) is not None:
            lines.append(f"{label}: {money[key]}")
    if money.get("treasury_support"):
        lines.append("Казначейское сопровождение: требуется")
    return "\n".join(lines)


def preliminary_summary(card: dict) -> dict:
    """Бесплатная предварительная сводка по уже разобранному извещению — без
    документов, без обращения к ИИ, той же формы, что и настоящая оценка
    (см. _SCHEMA), но заполнена только тем, что реально есть в структурных
    данных извещения. Чего там нет (пени, образцы, способ
    поставки — это всё только из текста контракта) — остаётся незаполненным
    до настоящей оценки. Подтверждённые требования товаров добавляет общий
    обработчик сведений; полнота проверки документов от этого не меняется."""
    from django.utils import timezone as _timezone

    dates = (card or {}).get("dates") or {}
    money = (card or {}).get("money") or {}
    result = {"preliminary": True}
    if dates.get("execution_end"):
        # dates.execution_end — datetime (см. notification._dt), не готовая строка,
        # как у настоящей оценки — приводим к тому же виду «ДД.ММ.ГГГГ» для одной
        # и той же строки таблицы в _risk_block.html.
        result["execution_deadline"] = {"date": _timezone.localtime(dates["execution_end"]).strftime("%d.%m.%Y")}
    security = []
    if money.get("app_guarantee_amount"):
        security.append(f"{money['app_guarantee_amount']} ₽")
    if money.get("app_guarantee_part"):
        security.append(f"{money['app_guarantee_part']}%")
    if security:
        result["application_security"] = " / ".join(security)
    if money.get("contract_guarantee_part"):
        contract_security = f"{money['contract_guarantee_part']}%"
        if money.get("treasury_support"):
            contract_security += "; требуется казначейское сопровождение"
        result["contract_security"] = contract_security
    elif money.get("treasury_support"):
        result["contract_security"] = "требуется казначейское сопровождение"
    return result


def build_context(card: dict, documents: list[dict], htmls: dict[str, str]) -> tuple[str, list[str]]:
    """htmls — {url: HTML документа} (services.documents_html: кэш, иначе ЕИС).
    Возвращает (полный контекст для промпта, имена реально прочитанных документов)."""
    parts = [_card_summary(card)] if card else []
    used_names = []
    for doc in documents:
        html = htmls.get(doc["url"])
        if not html:
            continue
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        parts.append(f"=== {doc['name']} ===\n{text}")
        used_names.append(doc["name"])
    full = "\n\n".join(p for p in parts if p)
    if len(full) > MAX_CONTEXT_CHARS:
        full = full[:MAX_CONTEXT_CHARS] + "\n…(обрезано по объёму)"
    return full, used_names


SYSTEM_PROMPT = (
    "Ты — специалист по участию в госзакупках (44-ФЗ/223-ФЗ) для производственной компании "
    "(полиграфия, сувенирка, текстиль, металлоизделия). Знаешь: ст. 96 44-ФЗ — участник вправе "
    "не вносить обеспечение исполнения контракта при подтверждённой добросовестности (3+ "
    "контракта за последние 3 года на сумму не менее 20% НМЦК, исполненных без неустоек и "
    "расторжений). Не делай вывод о нацрежиме по ОКПД2 или общим знаниям. Для него используются отдельные подтверждённые сведения по товарным позициям. ПП РФ №1875 и аналогичные акты (ПП 878, ПП 616 и др.) — ограничение допуска "
    "иностранной промышленной продукции по отдельным ОКПД2, требует подтверждения российского "
    "происхождения. Отвечай ТОЛЬКО валидным JSON без markdown, по-русски, конкретно и по цифрам "
    "из текста — без общих слов. Обязательно заполни ВСЕ перечисленные ключи, даже если "
    "по ним 'нет данных в тексте' — не пропускай ключи."
)

_SCHEMA = """{
  "execution_deadline": {"date": "срок исполнения всего контракта из текста в формате ДД.ММ.ГГГГ без времени, или null", "assessment": "1-2 предложения: реалистичен ли срок; при поставке по заявкам отдельно назови срок исполнения одной заявки"},
  "application_security": "сумма и/или % обеспечения заявки, или 'не требуется'/'нет данных'",
  "contract_security": "сумма и/или % обеспечения контракта, условия изменения (демпинг и т.п.), если есть",
  "security_exemption": "1 предложение: применимо ли освобождение по ст.96 44-ФЗ и что для этого нужно",
  "penalties": "конкретные цифры пени/неустойки/штрафов из текста контракта, если есть — иначе 'нет данных, нужен текст контракта'",
  "national_regime": "не извлекай повторно: требования берутся из сохранённых сведений товаров; верни 'см. сведения товаров'",
  "sample_requirements": "требуются ли образцы/испытания, в какой срок, за чей счёт — по тексту, или 'нет данных'",
  "delivery_mode": "по тексту контракта: поставка по заявкам заказчика (объём каждой партии определяется заявкой, заказчик не обязан выбрать весь объём) — опиши на каких условиях; или разовая поставка всего объёма единой партией; если в тексте нет явного указания — напиши 'не найдено явного указания — вероятно разовая поставка'",
  "risk_facts": {"documents_sufficient": "true только если прочитаны проект контракта или ТЗ с условиями исполнения", "execution_days": "целое число дней от заключения контракта до окончания исполнения ВСЕГО контракта, или null", "batch_days": "при поставке по заявкам — целое число календарных дней на исполнение ОДНОЙ заявки (рабочие дни переведи в календарные), иначе null", "application_security_percent": "явно указанный процент обеспечения заявки, число; 0 только если явно не требуется, иначе null", "contract_security_percent": "явно указанный процент обеспечения исполнения контракта, число; 0 только если явно не требуется, иначе null", "penalties_type": "standard только при подтверждённых стандартных условиях ответственности; enhanced при явно повышенных или дополнительных обязательствах; иначе unknown", "national_regime": "unknown; значение заполнит приложение из сохранённых сведений товаров", "samples": "none | required | impossible_deadline | unknown", "delivery_mode": "one_time | requests_with_end | requests_open_ended | unknown"},
  "legal_risks": "свободный текст 3-6 предложений: общая оценка юридических рисков по доступным данным",
  "risk_level": "одно слово: low (риски незначительны или их нет), medium (есть на что обратить внимание, но участвовать можно) или high (серьёзные риски, требуется отдельное решение перед участием) — твоя итоговая оценка по всем пунктам выше"
}"""

REQUIRED_KEYS = (
    "execution_deadline", "application_security", "contract_security", "security_exemption",
    "penalties", "national_regime", "sample_requirements", "delivery_mode", "risk_facts", "legal_risks", "risk_level",
)


def _user_prompt(context: str) -> str:
    return f"Документы закупки:\n{context}\n\nВерни JSON строго такой структуры:\n{_SCHEMA}"


def call_gateway(context: str, *, retry_hint: str = "") -> dict:
    """Один HTTP-вызов шлюза. Возвращает {'data': dict, 'usage': dict}."""
    from .ai_gateway import AIGatewayError, chat_json

    system = SYSTEM_PROMPT + (f" {retry_hint}" if retry_hint else "")
    try:
        return chat_json(system, _user_prompt(context), model=MODEL, max_tokens=1800)
    except AIGatewayError as exc:
        raise RiskAssessmentError(str(exc)) from exc


def assess(context: str) -> dict:
    """Один запрос + один повтор, если модель не вернула все обязательные ключи —
    проверено вживую 16.09.2026: с первого раза бывает, что 2 из 8 полей пропущены,
    хотя лимит токенов не исчерпан (см. докстринг модуля)."""
    result = call_gateway(context)
    missing = [key for key in REQUIRED_KEYS if key not in result["data"]]
    if missing:
        hint = f"В прошлый раз не хватило ключей: {', '.join(missing)}. Обязательно включи их все в этот раз."
        retry = call_gateway(context, retry_hint=hint)
        retry_missing = [key for key in REQUIRED_KEYS if key not in retry["data"]]
        if len(retry_missing) <= len(missing):
            result = retry
    return result
