"""Основной канал скачивания документов извещения — официальный SOAP-сервис ЕИС
(getDocsIP, «получатель машиночитаемых данных»), метод getDocsByReestrNumberRequest.

Публичная ссылка на файл (zakupki.gov.ru/.../filestore/...) на практике стабильно не
отвечает (проверено на проде — таймаут) — портал режет автоматические скачивания.
Поэтому здесь основной путь, а публичная ссылка (documents.fetch_document) — лишь
подстраховка в views.doc_preview на случай, если у ЕИС-токена кончится лимит запросов
(сервис недокументирован по лимитам) или сам сервис ляжет.

Метод возвращает ссылку(и) на ZIP-архив со ВСЕМИ документами извещения (не одним файлом) —
архив качаем отдельным запросом с тем же токеном в заголовке, дальше ищем внутри нужный
файл по имени. `list_archive_files`/`download_archive` намеренно отдельные от «найти один
файл» — это задел под будущий разбор всех документов извещения целиком (не только по клику).
"""
from __future__ import annotations

import datetime
import io
import logging
import os
import re
import time
import uuid
import zipfile
import hashlib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from django.core.cache import cache

logger = logging.getLogger(__name__)

SOAP_URL = "https://int.zakupki.gov.ru/eis-integration/services/getDocsIP"
REQUEST_TIMEOUT = 20
ARCHIVE_TIMEOUT = 90
MAX_ARCHIVE_BYTES = 60 * 1024 * 1024
# Предохранитель: сам по себе перебор архивов в fetch_document_via_eis ничем не
# ограничен по ОБЩЕМУ времени — а один ARCHIVE_TIMEOUT=90с на архив, при 7+ архивах
# подряд, легко перевешивает gunicorn --timeout 600 на единственном sync-воркере,
# кладя сайт целиком для ВСЕХ пользователей на десятки минут (см. серию
# WORKER TIMEOUT → SIGKILL 14-15.09.2026). С большим запасом ниже 600с.
ARCHIVE_LOOP_BUDGET_SECONDS = 120

_ENVELOPE = """<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
                   xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
  <soapenv:Header>
    <individualPerson_token>{token}</individualPerson_token>
  </soapenv:Header>
  <soapenv:Body>
    <ws:getDocsByReestrNumberRequest>
      <index>
        <id>{req_id}</id>
        <createDateTime>{created}</createDateTime>
        <mode>PROD</mode>
      </index>
      <selectionParams>
        <subsystemType>PRIZ</subsystemType>
        <reestrNumber>{reestr_number}</reestrNumber>
      </selectionParams>
    </ws:getDocsByReestrNumberRequest>
  </soapenv:Body>
</soapenv:Envelope>"""

_FAULT_RE = re.compile(r"<(?:\w+:)?faultstring>(.*?)</(?:\w+:)?faultstring>", re.S)
_JUNK_RE = re.compile(r"[^a-zа-яё0-9]+", re.I)


class EisDocsError(RuntimeError):
    pass


def token() -> str:
    return os.getenv("EIS_TOKEN", "").strip()


def _redact(text):
    secret = token()
    return text.replace(secret, "[скрыто]") if secret else text


def _open_eis(request, *, timeout, kind):
    from .eis_intake_rules import direct_mode, source_network_enabled
    if not source_network_enabled():
        raise EisDocsError("Внешние запросы ЕИС для этого окружения выключены.")
    if not direct_mode():
        # Legacy mode remains available until the approved cutover.
        return urlopen(request,timeout=timeout)
    from .eis_intake_transport import SafeError,secondary_open
    try:
        return secondary_open(request,timeout=timeout,kind=kind)
    except SafeError as exc:
        raise EisDocsError(str(exc)) from exc

def _soap_call(reestr_number: str, *, timeout: float = REQUEST_TIMEOUT) -> str:
    if not token():
        raise EisDocsError("Не задан EIS_TOKEN.")
    block_key = "eis-pmd-block:" + hashlib.sha256(token().encode()).hexdigest()
    if cache.get(block_key):
        raise EisDocsError("ЕИС временно заблокировал доступ ПМД; повторные запросы приостановлены.")
    body = _ENVELOPE.format(
        token=token(),
        req_id=uuid.uuid4(),
        created=datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        reestr_number=reestr_number,
    ).encode("utf-8")
    request = Request(SOAP_URL, data=body, method="POST", headers={
        "Content-Type": "text/xml; charset=utf-8",
    })
    try:
        with _open_eis(request, timeout=timeout, kind="secondary_soap") as response:
            text = response.read().decode("utf-8", errors="replace")
            try:
                root = ET.fromstring(text)
                has_error=False
                for node in root.iter():
                    if node.tag.rsplit("}", 1)[-1] == "errorInfo":
                        has_error=True
                        code = next((child.text for child in node if child.tag.rsplit("}",1)[-1]=="code"),None)
                        if code in ("13","34"):
                            from .eis_intake_rules import direct_mode
                            if direct_mode():
                                from .eis_intake_transport import block_quota,quota_diagnostic
                                block_quota(getattr(response,"headers",{}).get("Retry-After"),diagnostic=quota_diagnostic(text.encode("utf-8"),code,method="getDocsByReestrNumber"),attempt_at=getattr(response,"_intake_attempt_at",None))
                        if code == "34":
                            cache.set(block_key, True, timeout=int(os.getenv("EIS_ACCESS_BLOCK_RETRY_SECONDS", "3600")))
                if not has_error and any(node.tag.rsplit("}",1)[-1]=="archiveUrl" for node in root.iter()):
                    from .eis_intake_rules import direct_mode
                    if direct_mode():
                        from .eis_intake_transport import quota_success
                        quota_success(getattr(response,"_intake_attempt_at",None))
            except ET.ParseError:
                pass
            return text
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        fault = _FAULT_RE.search(detail)
        if fault:
            raise EisDocsError(f"ЕИС отклонил запрос документов: {_redact(fault.group(1))}") from exc
        raise EisDocsError(f"ЕИС ответил HTTP {exc.code} на запрос документов.") from exc
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise EisDocsError("Не удалось установить соединение с ЕИС при запросе документов.") from exc


def fetch_archive_urls(reestr_number: str, *, timeout: float = REQUEST_TIMEOUT) -> list[str]:
    """Ссылки на архивы документов извещения. Обычно один, но может быть несколько пакетов."""
    text = _soap_call(reestr_number, timeout=timeout)
    fault = _FAULT_RE.search(text)
    if fault:
        raise EisDocsError(f"ЕИС отклонил запрос документов: {_redact(fault.group(1))}")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise EisDocsError("ЕИС вернул некорректный XML вместо ответа сервиса документов.") from exc
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "errorInfo":
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: child.text or "" for child in node}
        detail = fields.get("message") or "Причина не указана."
        secret = token()
        if secret:
            detail = detail.replace(secret, "[скрыто]")
        code = fields.get("code", "")
        raise EisDocsError(f"ЕИС отклонил запрос документов (код {code}): {detail[:500]}")
    urls = [node.text.strip() for node in root.iter()
            if node.tag.rsplit("}", 1)[-1] == "archiveUrl" and node.text and node.text.strip()]
    if not urls:
        raise EisDocsError("ЕИС не вернул архив документов для этой закупки.")
    return urls


def download_archive(url: str, *, timeout: float = ARCHIVE_TIMEOUT) -> bytes:
    request = Request(url, headers={"individualPerson_token": token()})
    try:
        with _open_eis(request, timeout=timeout, kind="secondary_get") as response:
            data = response.read(MAX_ARCHIVE_BYTES + 1)
    except HTTPError as exc:
        raise EisDocsError(f"ЕИС ответил HTTP {exc.code} при скачивании архива.") from exc
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise EisDocsError("Не удалось скачать архив документов с ЕИС.") from exc
    if len(data) > MAX_ARCHIVE_BYTES:
        raise EisDocsError("Архив документов слишком большой.")
    return data


def _normalize(name: str) -> str:
    return _JUNK_RE.sub("", name.lower())


def list_archive_files(archive_data: bytes) -> dict[str, bytes]:
    """Все файлы внутри архива (плоско, разворачивая вложенные .zip). Задел под будущий
    разбор всех документов извещения целиком, не только одного по клику."""
    out: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(archive_data)) as zf:
            for n in zf.namelist():
                if n.endswith("/"):
                    continue
                data = zf.read(n)
                if n.lower().endswith(".zip"):
                    out.update(list_archive_files(data))
                else:
                    out[n] = data
    except zipfile.BadZipFile:
        pass
    return out


def find_file(archive_data: bytes, filename: str) -> tuple[bytes, str] | None:
    """Ищем в архиве конкретный файл по имени (без учёта пути и небуквенных различий)."""
    target = _normalize(filename)
    for path, data in list_archive_files(archive_data).items():
        if _normalize(path.rsplit("/", 1)[-1]) == target:
            return data, path
    return None


def fetch_document_via_eis(
    reestr_number: str, filename: str, *,
    timeout: float = REQUEST_TIMEOUT, archive_timeout: float = ARCHIVE_TIMEOUT,
    loop_budget: float = ARCHIVE_LOOP_BUDGET_SECONDS,
) -> bytes:
    """Достаём конкретный файл извещения через официальный канал ЕИС, когда публичная
    ссылка не отвечает. Пробует архивы по очереди, пока не найдёт файл — но не дольше
    loop_budget суммарно (предохранитель от WORKER TIMEOUT, см. её комментарий).

    timeout/archive_timeout/loop_budget по умолчанию — обычные (для интерактивного
    просмотра документа, где важнее дождаться реального ответа). Автооценка риска
    зовёт с более короткими значениями — там важнее быстро понять, что ЕИС недоступен,
    и уйти в аварийный режим, а не ждать десятки секунд впустую."""
    started = time.monotonic()
    urls = fetch_archive_urls(reestr_number, timeout=timeout)
    if len(urls) > 1:
        logger.warning("eis_docs: %d архивов у %s (%s) — редкий случай, следим", len(urls), reestr_number, filename)

    last_error: EisDocsError | None = None
    for i, url in enumerate(urls):
        elapsed = time.monotonic() - started
        if elapsed > loop_budget:
            logger.warning(
                "eis_docs: предохранитель сработал — %.0fс, дошёл до архива %d/%d для %s, дальше не иду",
                elapsed, i + 1, len(urls), reestr_number,
            )
            raise EisDocsError(
                f"ЕИС отвечает слишком долго ({len(urls)} архивов) — прервано по внутреннему таймауту."
            )
        attempt_started = time.monotonic()
        try:
            archive = download_archive(url, timeout=archive_timeout)
        except EisDocsError as exc:
            logger.warning("eis_docs: архив %d/%d — сбой за %.1fс: %s", i + 1, len(urls), time.monotonic() - attempt_started, exc)
            last_error = exc
            continue
        attempt_elapsed = time.monotonic() - attempt_started
        if attempt_elapsed > 20:
            logger.warning("eis_docs: архив %d/%d скачался, но за %.1fс — медленно", i + 1, len(urls), attempt_elapsed)
        found = find_file(archive, filename)
        if found:
            return found[0]
    if last_error:
        raise last_error
    raise EisDocsError("Файл не найден в архивах ЕИС для этой закупки.")
