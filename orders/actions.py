"""Order form calculations and writes, independent of tender pricing."""
from decimal import Decimal, DecimalException
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import DecimalField
from django.forms.models import model_to_dict

from .models import Order, OrderEstimate, OrderLine
from .pricing import LinePrice, calculate_order, line_amounts, money

SUMMARY = (
    ("total_cost", "Себестоимость"), ("sale_total", "Продажа"),
    ("vat", "НДС"), ("profit", "Прибыль"),
)


def visible_estimates(user):
    if not user.is_authenticated:
        return OrderEstimate.objects.none()
    return OrderEstimate.objects.all() if user.is_superuser else OrderEstimate.objects.filter(owner=user)


def _decimal(model, field, value, *, required=True, maximum=None):
    column = model._meta.get_field(field)
    return DecimalField(
        required=required, max_digits=column.max_digits, decimal_places=column.decimal_places,
        min_value=Decimal(0), max_value=maximum, label=column.verbose_name,
    ).clean(str(value).replace(",", ".") if value is not None else None)


def _text(model, field, value, *, required=False):
    label = model._meta.get_field(field)
    if not isinstance(value, str) or len(value.strip()) > label.max_length or (required and not value.strip()):
        raise ValidationError(f"Проверьте поле «{label.verbose_name}».")
    return value.strip()


def _json_amounts(values):
    return {key: None if value is None else str(value) for key, value in values.items()}


def stored_line(estimate, line):
    cost, sale, manual = line.unit_cost, line.sale_unit, line.manual_price
    if estimate.legacy_pricing:
        cost = line.material_unit + line.application_unit + line.logistics_unit
        if not cost and estimate.summary_snapshot.get("is_incomplete", True):
            cost = None
        group = (line.requirements or {}).get("source_group")
        # A group quote is not a per-unit price. Retain the original group
        # and totals in the historical snapshot; do not allocate by guess.
        sale = None if group or not line.nmck_unit else money(
            line.nmck_unit * (1 - estimate.reduction_percent / 100)
        )
        manual = True
    return {
        "id": line.pk, "name": line.name, "manual": manual,
        **_json_amounts({"quantity": line.quantity, "unit_cost": cost}),
        **_json_amounts({key: value for key, value in line_amounts(
            line.quantity, cost, sale, manual=manual,
        ).items() if key != "is_manual"}),
    }


def stored_summary(estimate):
    snapshot = estimate.summary_snapshot
    if not estimate.legacy_pricing:
        return snapshot
    purchase = snapshot.get("purchase_total")
    try:
        cost = str(Decimal(purchase) + estimate.russia_delivery) if purchase not in (None, "None") else None
    except DecimalException:
        cost = None
    return {
        "total_cost": cost, "sale_total": snapshot.get("rrp_total"),
        "vat": snapshot.get("vat"), "profit": snapshot.get("net_profit"),
    }


def price_payload(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        raise ValidationError("Проверьте товары заказа.")
    values = {
        "coefficient": _decimal(OrderEstimate, "coefficient", payload.get("coefficient")),
        "vat_rate_snapshot": _decimal(OrderEstimate, "vat_rate_snapshot", payload.get("vat"), maximum=100),
        "russia_delivery": _decimal(OrderEstimate, "russia_delivery", payload.get("delivery")),
        "extra_expenses": _decimal(OrderEstimate, "extra_expenses", payload.get("extra_expenses")),
    }
    rows, prices, ids = [], [], set()
    for raw in payload["lines"]:
        if not isinstance(raw, dict):
            raise ValidationError("Проверьте товары заказа.")
        pk, manual = raw.get("id"), raw.get("manual")
        if pk is not None and (type(pk) is not int or pk <= 0 or pk in ids):
            raise ValidationError("Позиции заказа повторяются.")
        ids.add(pk)
        if type(manual) is not bool:
            raise ValidationError("Проверьте режим цены.")
        name = _text(OrderLine, "name", raw.get("name", ""))
        quantity = _decimal(OrderLine, "quantity", raw.get("quantity"), required=False)
        cost = _decimal(OrderLine, "unit_cost", raw.get("unit_cost"), required=False)
        sale = _decimal(OrderLine, "sale_unit", raw.get("sale_unit"), required=False) if manual else None
        # A blank manually-priced historical row may have a group price,
        # so only explicit reset can put it on the general coefficient.
        rows.append({"id": pk, "name": name, "quantity": quantity, "unit_cost": cost, "manual": manual})
        prices.append(LinePrice(quantity, cost, sale, fixed_unknown=manual and sale is None))
    try:
        priced, summary = calculate_order(
            prices, values["coefficient"], values["vat_rate_snapshot"],
            values["russia_delivery"], values["extra_expenses"],
        )
        for row, result in zip(rows, priced):
            row["sale_unit"] = _decimal(OrderLine, "sale_unit", result["sale_unit"], required=False)
    except (ValueError, DecimalException) as exc:
        raise ValidationError("Проверьте суммы и коэффициент.") from exc
    return values, rows, priced, _json_amounts(summary)


def _legacy_same(estimate, existing, values, rows):
    if not estimate.legacy_pricing or len(existing) != len(rows):
        return False
    if any(getattr(estimate, key) != value for key, value in values.items()):
        return False
    for row in rows:
        line = existing.get(row["id"])
        if line is None:
            return False
        old = stored_line(estimate, line)
        if row["manual"] != old["manual"]:
            return False
        for field in ("quantity", "unit_cost", "sale_unit"):
            if row[field] != (Decimal(old[field]) if old[field] is not None else None):
                return False
    return True


@transaction.atomic
def save_order(user, payload, estimate_id=None, *, send_to_board=False):
    estimates = visible_estimates(user)
    if estimate_id is not None:
        estimate = estimates.select_for_update().get(pk=estimate_id)
        if payload.get("revision") != estimate.updated_at.isoformat():
            raise ValidationError("Заказ изменился. Откройте его заново.")
    else:
        try:
            request_key = UUID(payload["request_key"])
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValidationError("Обновите страницу заказа.") from exc
        estimate, created = OrderEstimate.objects.select_for_update().get_or_create(
            request_key=request_key, defaults={"owner": user, "legacy_pricing": False},
        )
        if estimate.owner_id != user.pk:
            raise OrderEstimate.DoesNotExist
        if not created:
            # A lost response can be retried with its original unsaved rows.
            # The first successful submission owns this creation key.
            if send_to_board:
                from tenders.workboards import send_order_to_board
                send_order_to_board(estimate, user)
            return estimate

    name = _text(OrderEstimate, "name", payload.get("name"), required=True)
    if "notes" in payload:
        notes = payload["notes"]
        if not isinstance(notes, str) or len(notes) > 5000:
            raise ValidationError("Проверьте комментарий к заказу (до 5000 символов).")
        estimate.notes = notes.strip()
    values, rows, _, summary = price_payload(payload)
    if any(not row["name"] for row in rows):
        raise ValidationError("Укажите наименование каждого товара.")
    existing = {line.pk: line for line in estimate.lines.filter(is_active=True)}
    kept = {row["id"] for row in rows if row["id"] is not None}
    removed = payload.get("removed_line_ids", [])
    if not isinstance(removed, list) or any(type(pk) is not int for pk in removed):
        raise ValidationError("Некорректные исключаемые позиции заказа.")
    removed = set(removed)
    if kept & removed or kept | removed != set(existing):
        raise ValidationError("Состав заказа неполный или содержит чужие позиции. Обновите страницу.")
    if estimate.order_id:
        order = Order.objects.select_for_update().get(pk=estimate.order_id)
        if order.commercial_items.filter(order_line__estimate=estimate).exists() and (kept != set(existing) or len(rows) != len(existing)):
            raise ValidationError("Состав заказа уже передан на доску.")
    else:
        order = Order.objects.create(name=name)
    if order.name != name:
        order.name = name
        order.save(update_fields=["name", "updated_at"])
    estimate.order = order
    estimate.name = name
    if not estimate.order_number:
        estimate.order_number = str(order.pk)
    preserve_legacy = _legacy_same(estimate, existing, values, rows)
    if not preserve_legacy:
        if estimate.legacy_pricing and (existing or estimate.summary_snapshot):
            estimate.original_calculation = {
                "summary": estimate.summary_snapshot,
                "terms": _json_amounts({key: getattr(estimate, key) for key in (
                    "reduction_percent", "russia_delivery", "vat_rate_snapshot",
                )}),
                "lines": [
                    {field.attname: getattr(line, field.attname) for field in line._meta.concrete_fields}
                    for line in existing.values()
                ],
            }
        for key, value in values.items():
            setattr(estimate, key, value)
        estimate.legacy_pricing = False
        estimate.summary_snapshot = summary
    estimate.save()
    estimate.lines.filter(pk__in=removed).update(is_active=False)
    for position, row in enumerate(rows):
        line = existing.get(row["id"]) or OrderLine(estimate=estimate)
        line.name, line.sort_order = row["name"], position
        if not preserve_legacy:
            line.quantity, line.unit_cost = row["quantity"], row["unit_cost"]
            line.sale_unit, line.manual_price = row["sale_unit"], row["manual"]
        line.save()
    if send_to_board:
        from tenders.workboards import send_order_to_board
        send_order_to_board(estimate, user)
    return estimate


@transaction.atomic
def duplicate_order(user, estimate_id):
    original = visible_estimates(user).select_for_update().get(pk=estimate_id)
    values = model_to_dict(original, exclude=["id", "owner", "order", "legacy_calculation_id"])
    values["name"] = f"{original.name} (копия)"[:OrderEstimate._meta.get_field("name").max_length]
    order = Order.objects.create(name=values["name"])
    copy = OrderEstimate.objects.create(
        **(values | {"order_number": str(order.pk)}), owner=user, order=order,
        legacy_pricing=original.legacy_pricing, original_calculation=original.original_calculation,
    )
    OrderLine.objects.bulk_create([
        OrderLine(estimate=copy, **model_to_dict(line, exclude=["id", "estimate"]),
                  nmck_unit=line.nmck_unit) for line in original.lines.filter(is_active=True)
    ])
    return copy


@transaction.atomic
def delete_order(user, estimate_id):
    estimate = visible_estimates(user).select_for_update().get(pk=estimate_id)
    order = Order.objects.select_for_update().filter(pk=estimate.order_id).first()
    if order and (hasattr(order, "workboard_card") or order.commercial_items.exists()):
        raise ValidationError("У заказа есть связанные работы.")
    estimate.delete()
    if order and not order.estimates.exists():
        order.delete()
