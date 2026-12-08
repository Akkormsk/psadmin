"""Клиент к API Модульбанка — только чтение входящих платежей.

Токен с правами ``account-info`` + ``operation-history`` не может двигать деньги,
поэтому здесь принципиально нет ни одного метода записи в банк.

Документация: https://api.modulbank.ru/
"""

import hashlib
import hmac
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

API_ROOT = "https://api.modulbank.ru/v1"
MOSCOW = ZoneInfo("Europe/Moscow")

# Направление платежа в терминах Модульбанка.
INCOMING = "Debet"

# Окно, за которое показываем и синхронизируем платежи, — «последний месяц».
WINDOW_DAYS = 31


class ModulbankError(Exception):
    """Любая проблема при обращении к банку — сеть, авторизация, формат ответа."""


def _request(path, payload):
    token = (settings.MODULBANK_TOKEN or "").strip()
    if not token:
        raise ModulbankError("Не задан MODULBANK_TOKEN")
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(f"{API_ROOT}/{path}", data=body, method="POST")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")
    if settings.MODULBANK_SANDBOX:
        request.add_header("sandbox", "on")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise ModulbankError(f"HTTP {error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise ModulbankError(f"Сеть недоступна: {error.reason}") from error
    except json.JSONDecodeError as error:
        raise ModulbankError("Банк вернул не JSON") from error


def list_accounts():
    """Компании пользователя и их счета — нужно один раз, чтобы взять accountId."""
    return _request("account-info", {})


def _digest_accounts(companies):
    """Из ответа account-info: (свои реквизиты, {id счёта: номер счёта}).

    Свои реквизиты (ИНН/ОГРН компаний, ИНН банка, номера всех счетов) нужны, чтобы
    отличать переводы между собственными счетами от реальных платежей клиентов.
    """
    own_keys = set()
    id_to_number = {}
    for company in companies:
        for field in ("Inn", "Kpp", "Ogrn"):
            if company.get(field):
                own_keys.add(str(company[field]))
        for account in company.get("bankAccounts", []):
            if account.get("number"):
                own_keys.add(str(account["number"]))
            if account.get("bankInn"):
                own_keys.add(str(account["bankInn"]))
            if account.get("id") and account.get("number"):
                id_to_number[str(account["id"])] = str(account["number"])
    return own_keys, id_to_number


def _to_decimal(value):
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_moscow(value):
    if not value:
        return None
    try:
        naive = datetime.fromisoformat(value)
    except ValueError:
        return None
    if timezone.is_aware(naive):
        return naive
    return naive.replace(tzinfo=MOSCOW)


def fetch_incoming(account_id, date_from, date_till):
    """Все входящие операции по счёту за период (с постраничной догрузкой)."""
    collected = []
    skip = 0
    while True:
        page = _request(
            f"operation-history/{account_id}",
            {
                "category": INCOMING,
                "from": date_from.isoformat(),
                "till": date_till.isoformat(),
                "records": 50,
                "skip": skip,
            },
        )
        if not isinstance(page, list):
            raise ModulbankError("Некорректный ответ истории операций")
        if not page:
            break
        collected.extend(page)
        if len(page) < 50:
            break
        skip += 50
    return collected


def _is_internal(operation, own_keys):
    contragent_account = operation.get("contragentBankAccountNumber") or ""
    return bool(own_keys) and (
        (operation.get("contragentInn") or "") in own_keys or contragent_account in own_keys
    )


@transaction.atomic
def upsert_operation(operation, own_keys=None, *, account_numbers=None):
    """Сохранить одну транзакцию из банка. Возвращает (BankPayment, created) или None."""
    from .models import BankPayment, BankSyncState

    if not isinstance(operation, dict) or not operation.get("id"):
        return None
    if operation.get("category") != INCOMING:
        return None

    if own_keys is None or account_numbers is None:
        state = BankSyncState.load()
        if own_keys is None:
            own_keys = set(state.own_identifiers)
        if account_numbers is None:
            selected = set(_account_ids())
            if selected and selected.issubset(state.synced_accounts):
                account_numbers = {state.synced_accounts[key] for key in selected}

    executed_at = _parse_moscow(operation.get("executed") or operation.get("created"))
    amount = _to_decimal(operation.get("amount"))
    payments = BankPayment.objects.select_for_update()
    payment = payments.filter(external_id=operation["id"]).first()
    created = False
    if payment is None:
        if amount is None:
            return None
        payment, created = payments.get_or_create(external_id=operation["id"],
            defaults={"amount": amount, "operation_date": executed_at.astimezone(MOSCOW).date() if executed_at else timezone.localdate()})

    # A partial bank response cannot erase already received details or
    # manufacture a zero amount. Preserve the bank identity and local flags.
    fields = {
        "status": "status", "direction": "category", "currency": "currency",
        "counterparty_name": "contragentName", "counterparty_inn": "contragentInn",
        "counterparty_account": "contragentBankAccountNumber", "counterparty_bank": "contragentBankName",
        "payment_purpose": "paymentPurpose", "doc_number": "docNumber", "account_number": "bankAccountNumber",
    }
    defaults = {field: operation[key] for field, key in fields.items()
                if operation.get(key) not in (None, "")}
    if amount is not None:
        defaults["amount"] = amount
    if executed_at is not None:
        defaults.update(executed_at=executed_at, operation_date=executed_at.astimezone(MOSCOW).date())
    for field, value in defaults.items():
        setattr(payment, field, value)
    payment.is_internal = _is_internal({
        "contragentInn": payment.counterparty_inn,
        "contragentBankAccountNumber": payment.counterparty_account,
    }, own_keys)
    defaults["is_internal"] = payment.is_internal
    if account_numbers is not None and payment.account_number:
        payment.is_in_scope = payment.account_number in account_numbers
        defaults["is_in_scope"] = payment.is_in_scope
    payment.raw = operation
    payment.save(update_fields=[*defaults, "raw", "updated_at"])
    return payment, created


def _account_ids():
    raw = (settings.MODULBANK_ACCOUNT_ID or "").strip()
    return [item.strip() for item in raw.split(",") if item.strip()]


def sync(days=WINDOW_DAYS):
    """Refresh incoming payments without deleting records or manual visibility."""
    from .models import BankPayment, BankSyncState

    account_ids = _account_ids()
    if not account_ids:
        raise ModulbankError("Не задан MODULBANK_ACCOUNT_ID")
    own_keys, id_to_number = _digest_accounts(list_accounts())
    if not set(account_ids).issubset(id_to_number):
        raise ModulbankError("Не все настроенные счета подтверждены банком")
    wanted_numbers = {id_to_number[i] for i in account_ids}

    till = timezone.localdate()
    since = till - timedelta(days=days)
    operations = []
    for account_id in account_ids:
        for operation in fetch_incoming(account_id, since, till):
            if not isinstance(operation, dict):
                raise ModulbankError("Некорректная банковская операция")
            if not operation.get("bankAccountNumber"):
                operation = {**operation, "bankAccountNumber": id_to_number[account_id]}
            operations.append(operation)

    with transaction.atomic():
        state = BankSyncState.objects.select_for_update().get_or_create(pk=1)[0]
        touched = sum(bool(upsert_operation(operation, own_keys, account_numbers=wanted_numbers))
                      for operation in operations)
        known = BankPayment.objects.exclude(account_number="")
        known.filter(account_number__in=wanted_numbers, is_in_scope=False).update(is_in_scope=True)
        known.exclude(account_number__in=wanted_numbers).filter(is_in_scope=True).update(is_in_scope=False)
        state.last_synced_at = timezone.now()
        state.last_status = f"Готово, платежей обработано: {touched}"
        state.own_identifiers = sorted(own_keys)
        state.synced_accounts = id_to_number
        state.save(update_fields=["last_synced_at", "last_status", "own_identifiers", "synced_accounts"])
    return touched


def record_sync_error(message):
    from .models import BankSyncState

    state = BankSyncState.load()
    state.last_synced_at = timezone.now()
    state.last_status = f"Ошибка: {message}"[:255]
    state.save(update_fields=["last_synced_at", "last_status"])


def verify_webhook(operation_id, provided_hash):
    """Подпись веб-хука для токена, сгенерированного в ЛК: SHA1(token[:10] + '&' + id)."""
    token = (settings.MODULBANK_TOKEN or "").strip()
    if not (token and operation_id and provided_hash):
        return False
    expected = hashlib.sha1(f"{token[:10]}&{operation_id}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(expected, str(provided_hash).lower())
