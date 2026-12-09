"""Business actions shared by calculator views and assistant adapters."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from .models import CalculatorSettings, Estimate, EstimateGroup, EstimateLine, PriceItem
from .services import calculate_sheet_estimate


class CalculatorActionError(Exception):
    pass


def _calculation_values(values):
    try:
        calculator_type = values.get("calculator_type", Estimate.TYPE_SHEET)
        if calculator_type not in {Estimate.TYPE_SHEET, Estimate.TYPE_WIDE}:
            raise ValueError
        raw_lines = values.get("lines", [])
        if isinstance(raw_lines, str):
            raw_lines = json.loads(raw_lines)
        product_quantity = max(1, int(values.get("product_quantity", 1)))
        work_hours = Decimal(str(values.get("work_hours", "0")))
        if not isinstance(raw_lines, list) or work_hours < 0 or (work_hours * 2) % 1:
            raise ValueError
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError) as exc:
        raise CalculatorActionError("Проверьте тираж, часы и добавленные строки.") from exc
    items = PriceItem.objects.in_bulk([row.get("item_id") for row in raw_lines if isinstance(row, dict) and row.get("item_id")])
    lines = []
    for row in raw_lines:
        try:
            quantity = Decimal(str(row.get("quantity", "0")))
            category = row["category"]
            if not quantity.is_finite() or quantity < 0:
                raise ValueError
            if quantity == 0 and row.get("id") is None:
                continue
            item = items.get(int(row["item_id"])) if row.get("item_id") else None
            custom = bool(row.get("custom"))
            price = Decimal(str(row.get("unit_price"))) if custom else item.effective_unit_price
            name = str(row.get("name", "")).strip() if custom else item.name
            if not name or price < 0:
                raise ValueError
            lines.append({"id": row.get("id"), "creation_key": row.get("creation_key"), "category": category, "quantity": quantity, "unit_price": price, "name": name, "item": item, "custom": custom})
        except (KeyError, TypeError, ValueError, InvalidOperation, AttributeError) as exc:
            raise CalculatorActionError("Одна из строк расчёта заполнена неверно.") from exc
    return calculator_type, product_quantity, work_hours, lines


def calculate_estimate(values):
    calculator_type, product_quantity, work_hours, lines = _calculation_values(values)
    settings = CalculatorSettings.objects.filter(pk=1).first() or CalculatorSettings(pk=1)
    summary = calculate_sheet_estimate(lines, product_quantity, work_hours, settings, calculator_type)
    return calculator_type, product_quantity, work_hours, lines, settings, summary


def estimate_lines(estimate):
    return [{"id": line.pk, "creation_key": str(line.creation_key) if line.creation_key else None,
             "category": line.category, "item_id": line.price_item_id, "name": line.name_snapshot,
             "unit_price": str(line.unit_price_snapshot), "quantity": str(line.quantity), "custom": line.is_custom}
            for line in estimate.lines.filter(is_active=True)]


def _creation_key(value):
    if value in (None, ""):
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CalculatorActionError("Некорректный ключ создания.") from exc


def _saved_estimate(estimate, *, replayed=False):
    return {"estimate_id": estimate.pk, "name": estimate.name, "calculator_type": estimate.calculator_type,
            "summary": estimate.summary_snapshot, "lines": estimate_lines(estimate),
            "revision": estimate.updated_at.isoformat(),
            "saved_at": timezone.localtime(estimate.updated_at).strftime("%H:%M"), "replayed": replayed}


@transaction.atomic
def save_estimate(actor, values, estimate_id=None):
    editing = estimate_id is not None
    if editing:
        estimate = estimate_for_user(actor, estimate_id, lock=True)
        if values.get("revision") != estimate.updated_at.isoformat():
            raise CalculatorActionError("Расчёт изменился. Откройте его заново.")
    else:
        request_key = _creation_key(values.get("request_key"))
        if request_key:
            estimate, created = Estimate.objects.select_for_update().get_or_create(
                request_key=request_key, defaults={"owner": actor})
            if estimate.owner_id != actor.pk:
                raise CalculatorActionError("Расчёт не найден или недоступен")
            if not created:
                return _saved_estimate(estimate, replayed=True)
        else:
            estimate = Estimate(owner=actor)

    calculator_type, product_quantity, work_hours, lines, settings, summary = calculate_estimate(values)
    existing = {line.pk: line for line in estimate.lines.all()} if estimate.pk else {}
    by_key = {line.creation_key: line for line in existing.values() if line.creation_key}
    removed = values.get("removed_line_ids", [])
    try:
        if isinstance(removed, str):
            removed = json.loads(removed)
        if not isinstance(removed, list) or any(type(pk) is not int or pk not in existing for pk in removed):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise CalculatorActionError("Некорректные удаляемые строки расчёта.") from exc
    removed = set(removed)
    kept, keys, pending = set(), set(), []
    for row in lines:
        pk, key = row["id"], _creation_key(row["creation_key"])
        if pk is not None:
            if type(pk) is not int or pk not in existing:
                raise CalculatorActionError("Строка не принадлежит этому расчёту.")
            line = existing[pk]
            if key and key != line.creation_key:
                raise CalculatorActionError("Не совпадает ключ строки расчёта.")
        elif key and key in by_key:
            line = by_key[key]
        else:
            if editing and key is None:
                raise CalculatorActionError("Для новой строки требуется ключ создания.")
            line = EstimateLine(estimate=estimate, creation_key=key)
        if (line.pk and (not line.is_active or line.pk in kept or line.pk in removed)) or (key and key in keys):
            raise CalculatorActionError("Повторная или исключённая строка расчёта.")
        if line.pk:
            kept.add(line.pk)
        if key:
            keys.add(key)
        line.category, line.price_item = row["category"], row["item"]
        line.name_snapshot, line.unit_price_snapshot = row["name"], row["unit_price"]
        line.quantity, line.is_custom = row["quantity"], row["custom"]
        pending.append(line)
    if any(line.is_active and pk not in kept and pk not in removed for pk, line in existing.items()):
        raise CalculatorActionError("В сохранении отсутствуют существующие строки. Обновите расчёт.")

    estimate.name = str(values.get("name", "")).strip() or "Новый расчёт"
    estimate.comment = str(values.get("comment", "")).strip()[:300]
    estimate.calculator_type = calculator_type
    estimate.product_quantity = product_quantity
    estimate.work_hours = work_hours
    estimate.settings_snapshot = {"hourly_rate": str(settings.hourly_rate), "material_coefficient": str(settings.material_coefficient), "time_coefficient": str(settings.time_coefficient)}
    if calculator_type == Estimate.TYPE_SHEET:
        estimate.settings_snapshot["sheet_setup_fee"] = str(settings.sheet_setup_fee)
    estimate.summary_snapshot = {key: str(value) for key, value in summary.items()}
    estimate.save()
    for line in pending:
        line.estimate = estimate
        line.save()
    estimate.lines.filter(pk__in=removed).update(is_active=False)
    return _saved_estimate(estimate)


def estimate_for_user(actor, estimate_id, *, lock=False):
    query = Estimate.objects
    if lock:
        query = query.select_for_update()
    estimate = query.filter(pk=estimate_id).first()
    if estimate is None or (not actor.is_superuser and estimate.owner_id != actor.pk):
        raise CalculatorActionError("Расчёт не найден или недоступен")
    return estimate


def duplicate_estimate(actor, estimate_id):
    original = estimate_for_user(actor, estimate_id)
    lines = list(original.lines.filter(is_active=True))
    copy = Estimate.objects.create(
        owner=actor,
        calculator_type=original.calculator_type,
        name=f"{original.name} (копия)"[:200],
        comment=original.comment,
        product_quantity=original.product_quantity,
        work_hours=original.work_hours,
        settings_snapshot=original.settings_snapshot,
        summary_snapshot=original.summary_snapshot,
    )
    EstimateLine.objects.bulk_create([
        EstimateLine(
            estimate=copy, category=line.category, price_item=line.price_item,
            name_snapshot=line.name_snapshot, unit_name=line.unit_name,
            unit_price_snapshot=line.unit_price_snapshot, quantity=line.quantity,
            is_custom=line.is_custom,
        ) for line in lines
    ])
    return {"estimate_id": copy.pk, "source_estimate_id": original.pk, "name": copy.name}


def delete_estimate(actor, estimate_id):
    estimate = estimate_for_user(actor, estimate_id)
    estimate.delete()
    return {"estimate_id": estimate_id, "deleted": True}


def bulk_estimates(actor, values):
    if not isinstance(values, dict):
        raise CalculatorActionError("Некорректные параметры массового действия")
    action = values.get("action")
    estimate_ids = values.get("estimate_ids")
    if action not in {"group", "ungroup", "delete"} or not isinstance(estimate_ids, list):
        raise CalculatorActionError("Неизвестное массовое действие")
    ids = [value for value in estimate_ids if isinstance(value, int) and not isinstance(value, bool)]
    estimates = Estimate.objects.filter(pk__in=ids)
    if not actor.is_superuser:
        estimates = estimates.filter(owner=actor)
    estimates = list(estimates)
    if not estimates:
        raise CalculatorActionError("Выберите хотя бы один расчёт")
    if action == "group":
        name = str(values.get("name", "")).strip()[:200]
        if not name:
            raise CalculatorActionError("Укажите название группы")
        if len({estimate.calculator_type for estimate in estimates}) != 1:
            raise CalculatorActionError("В одну группу можно собрать расчёты одного калькулятора")
        group, _ = EstimateGroup.objects.get_or_create(
            owner=actor, calculator_type=estimates[0].calculator_type, name=name,
        )
        Estimate.objects.filter(pk__in=[estimate.pk for estimate in estimates]).update(group=group)
        return {"action": action, "group_id": group.pk, "changed": len(estimates)}
    if action == "ungroup":
        Estimate.objects.filter(pk__in=[estimate.pk for estimate in estimates]).update(group=None)
        return {"action": action, "changed": len(estimates)}
    deleted = [estimate.pk for estimate in estimates]
    Estimate.objects.filter(pk__in=deleted).delete()
    return {"action": action, "deleted_ids": deleted, "changed": len(deleted)}
