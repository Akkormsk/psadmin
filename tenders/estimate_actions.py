"""Shared saved-estimate operations for web UI and assistant channels."""
from django.db import transaction
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from decimal import Decimal, InvalidOperation
import json
import re

from .models import Order, OrderEstimate, OrderLine, TenderEstimate, TenderLine
from .services import calculate_tender, calculation_group_quotes


class EstimateActionError(ValueError):
    pass


def estimate_for_user(user, estimate_id, pipeline):
    model = TenderEstimate if pipeline else OrderEstimate
    estimate = model.objects.filter(pk=estimate_id).first()
    if estimate is None or (not user.is_superuser and estimate.owner_id != user.pk):
        raise EstimateActionError("Расчёт не найден или недоступен")
    return estimate


@transaction.atomic
def duplicate_estimate(user, estimate_id, pipeline):
    original = estimate_for_user(user, estimate_id, pipeline)
    model = TenderEstimate if pipeline else OrderEstimate
    line_model = TenderLine if pipeline else OrderLine
    name = f"{original.name} (копия)"[:300]
    fields = {
        "owner": user, "name": name,
        "reduction_percent": original.reduction_percent,
        "russia_delivery": original.russia_delivery,
        "vat_rate_snapshot": original.vat_rate_snapshot,
        "summary_snapshot": original.summary_snapshot,
        "document_analysis": original.document_analysis,
    }
    if pipeline:
        fields.update(tender=original.tender, tender_number=original.tender_number, result_notes="")
    else:
        fields.update(order=Order.objects.create(name=name), order_number=original.order_number, notes="")
    new_estimate = model.objects.create(**fields)
    line_model.objects.bulk_create([
        line_model(
            estimate=new_estimate, sort_order=line.sort_order, name=line.name,
            quantity=line.quantity, nmck_unit=line.nmck_unit,
            material_unit=line.material_unit, application_unit=line.application_unit,
            logistics_unit=line.logistics_unit, product_url=line.product_url,
            comment=line.comment, requirements=line.requirements, group_key=line.group_key, group_name=line.group_name,
            **({"commercial_item_id": line.commercial_item_id, "component_id": line.component_id} if pipeline else {}),
        )
        for line in original.lines.all()
    ])
    return {"estimate_id": new_estimate.pk, "pipeline": bool(pipeline)}


@transaction.atomic
def delete_estimate(user, estimate_id, pipeline):
    estimate = estimate_for_user(user, estimate_id, pipeline)
    estimate.delete()
    return {"deleted": True, "estimate_id": estimate_id, "pipeline": bool(pipeline)}

@transaction.atomic
def set_tender_estimate_status(user, estimate_id, status):
    from tender_selection.models import Tender
    from tender_selection.services import archive_tender

    estimate = estimate_for_user(user, estimate_id, True)
    if not estimate.tender_id or status not in dict(Tender.OUTCOME_STATUS_CHOICES):
        raise EstimateActionError("Неверный статус или тендер недоступен")
    if status == Tender.OUTCOME_PENDING and (estimate.summary_snapshot or {}).get("is_incomplete", True):
        raise EstimateActionError("Завершите расчёт перед переходом в торги")
    tender = Tender.objects.select_for_update().get(pk=estimate.tender_id)
    if status == Tender.OUTCOME_PENDING and tender.outcome_status == Tender.OUTCOME_DRAFT:
        from tender_selection.results import capture_participation
        estimate = TenderEstimate.objects.select_for_update().get(pk=estimate.pk)
        capture_participation(estimate, tender)
    tender.outcome_status = status
    tender.save(update_fields=["outcome_status"])
    if status == Tender.OUTCOME_NOT_PARTICIPATED:
        archive_tender(tender)
    return {"status": status, "label": tender.get_outcome_status_display(), "tender_id": tender.pk,
            "requires_result": status in {Tender.OUTCOME_LOST, Tender.OUTCOME_WON}}


@transaction.atomic
def set_order_estimate_status(user, estimate_id, status):
    estimate = estimate_for_user(user, estimate_id, False)
    if status not in dict(Order.STATUS_CHOICES):
        raise EstimateActionError("Недопустимый статус заказа")
    if not estimate.order_id:
        estimate.order = Order.objects.create(name=estimate.name)
        estimate.save(update_fields=["order"])
    order = estimate.order
    order.status = status
    order.save(update_fields=["status", "updated_at"])
    return {"status": status, "label": order.get_status_display(), "order_id": order.pk}

def _number(value, default="0"):
    return Decimal(str(value or default).replace(",", "."))

@transaction.atomic
def persist_estimate(user, data, estimate, settings, *, pipeline=False):
    """Parse the posted tender state and write it to ``estimate`` (creating
    one when it is ``None``). Returns ``(estimate, error, meta)`` — ``error``
    is a message string when nothing was saved, ``meta`` carries
    ``incomplete`` and the parsed ``posted_lines`` / ``posted_analysis``
    (kept even on a validation error so the form can re-render them).
    Shared by the plain form POST and the autosave endpoint."""
    meta = {"incomplete": False, "posted_lines": None, "posted_analysis": None}
    if pipeline and estimate and estimate.tender_id:
        from tender_selection.models import Tender
        Tender.objects.select_for_update().get(pk=estimate.tender_id)
    if estimate and estimate.pk:
        estimate = type(estimate).objects.select_for_update().get(pk=estimate.pk)
    if pipeline and estimate and estimate.tender_id and estimate.tender.v2_commercial_items.filter(provenance__card_edit__isnull=False).exists():
        from .product_editing import save_route_prices
        try:
            estimate = save_route_prices(user, estimate, data)
        except (ValueError, TypeError) as exc:
            return estimate, str(exc), meta
        meta['incomplete'] = estimate.summary_snapshot.get('is_incomplete', True)
        return estimate, None, meta
    if pipeline and estimate and estimate.status == TenderEstimate.Status.FINALIZED:
        return estimate, "Зафиксированный расчёт нельзя изменить. Создайте его копию.", meta
    try:
        raw_lines = json.loads(data.get("lines_json", "[]"))
        raw_analysis = json.loads(data.get("document_analysis_json", "{}"))
    except json.JSONDecodeError:
        return estimate, "Проверьте товарные позиции.", meta
    meta["posted_lines"] = raw_lines if isinstance(raw_lines, list) else []
    meta["posted_analysis"] = raw_analysis if isinstance(raw_analysis, dict) else {}
    try:
        tender_number = data.get("tender_number", "").strip()
        name = data.get("name", "").strip()
        reduction_percent = _number(data.get("reduction_percent"), str(settings.default_reduction_percent))
        russia_delivery = _number(data.get("russia_delivery"))
        if not tender_number or not name or not Decimal("0") <= reduction_percent <= Decimal("100") or russia_delivery < 0:
            raise ValueError
        lines = []
        line_ids, seen_ids = [], set()
        group_names = {}
        existing_lines = {line.pk: line for line in estimate.lines.all()} if estimate and estimate.pk else {}
        if (any(line.group_key for line in existing_lines.values()) and
                not any(isinstance(row, dict) and ("group_key" in row or row.get("id") in existing_lines) for row in meta["posted_lines"])):
            raise ValueError
        source_quotes = {line.requirements.get("source_item_id"): line.requirements.get("source_group") for line in existing_lines.values() if isinstance(line.requirements, dict) and isinstance(line.requirements.get("source_group"), dict) and line.requirements.get("source_group")}
        calculation_complete = True
        for row in meta["posted_lines"]:
            if not isinstance(row, dict):
                raise ValueError
            existing = existing_lines.get(row.get("id"))
            if row.get('id') is not None:
                if type(row['id']) is not int or existing is None or row['id'] in seen_ids:
                    raise ValueError
                seen_ids.add(row['id'])
            line_ids.append(existing.pk if existing else None)
            group_key = str(row.get("group_key", existing.group_key if existing else "") or "").strip()
            group_name = str(row.get("group_name", existing.group_name if existing else "") or "").strip()
            if (bool(group_key) != bool(group_name) or len(group_name) > 120 or
                    (group_key and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", group_key))):
                raise ValueError
            if group_key:
                if group_key in group_names and group_names[group_key] != group_name:
                    raise ValueError
                group_names[group_key] = group_name
            requirements = row.get("requirements", existing.requirements if existing else {})
            line = {"group_key": group_key, "group_name": group_name,
                "name": str(row.get("name", "")).strip(),
                "quantity": _number(row.get("quantity")),
                "nmck_unit": _number(row.get("nmck_unit")),
                "material_unit": _number(row.get("material_unit")),
                "application_unit": _number(row.get("application_unit")),
                "logistics_unit": _number(row.get("logistics_unit")),
                "product_url": str(row.get("product_url", "")).strip(),
                "comment": str(row.get("comment", "")).strip(),
                "requirements": requirements if isinstance(requirements, dict) else {},
            }
            if pipeline and existing:
                line.update(commercial_item_id=existing.commercial_item_id, component_id=existing.component_id)
                if existing.commercial_item_id or existing.component_id:
                    source_id = (existing.requirements or {}).get('source_item_id')
                    supplied_id = line['requirements'].get('source_item_id')
                    if supplied_id is not None and supplied_id != source_id:
                        raise ValueError
                    if source_id is not None:
                        line['requirements'] = {**line['requirements'], 'source_item_id': source_id}
            supplied_quote = line["requirements"].get("source_group")
            stored_quote = source_quotes.get(line["requirements"].get("source_item_id"))
            if supplied_quote and supplied_quote != stored_quote:
                raise ValueError
            if stored_quote:
                from copy import deepcopy
                line["requirements"]["source_group"] = deepcopy(stored_quote)
            has_expense = any(line[key] > 0 for key in ("material_unit", "application_unit", "logistics_unit"))
            if min(line["quantity"], line["nmck_unit"], line["material_unit"], line["application_unit"], line["logistics_unit"]) < 0:
                raise ValueError
            if not line["name"] or line["quantity"] <= 0 or not has_expense:
                calculation_complete = False
            lines.append(line)
        if not lines:
            lines.append({"name": "", "quantity": Decimal("0"), "nmck_unit": Decimal("0"), "material_unit": Decimal("0"), "application_unit": Decimal("0"), "logistics_unit": Decimal("0"), "product_url": "", "comment": "", "requirements": {}})
            line_ids.append(None)
            calculation_complete = False
    except (ValueError, TypeError, InvalidOperation):
        return estimate, "Проверьте реквизиты тендера и товарные позиции.", meta

    quotes = calculation_group_quotes(lines)
    if pipeline and estimate and estimate.tender_id:
        from .tender_data import prepare_tender_for_write
        try:
            prepare_tender_for_write(estimate.tender)
        except ValueError as exc:
            return estimate, str(exc), meta
    if any(line["nmck_unit"] <= 0 and line.get("group_key") not in quotes for line in lines):
        calculation_complete = False
    _calculated, summary = calculate_tender(lines, reduction_percent, russia_delivery, settings.vat_rate)
    estimate = estimate or (TenderEstimate(owner=user) if pipeline else OrderEstimate(owner=user))
    if user.is_superuser and data.get("owner_id"):
        estimate.owner = get_object_or_404(get_user_model(), pk=data["owner_id"])
    estimate.tender_number = tender_number[:100]
    estimate.name = name[:300]
    estimate.reduction_percent = reduction_percent
    estimate.russia_delivery = russia_delivery
    estimate.result_notes = data.get("result_notes", "").strip()[:5000]
    estimate.vat_rate_snapshot = settings.vat_rate
    conditions_basis = (estimate.summary_snapshot or {}).get('conditions_fingerprint') if pipeline else None
    estimate.summary_snapshot = {key: value if key == "groups" else str(value) for key, value in summary.items()}
    estimate.summary_snapshot["is_incomplete"] = not calculation_complete
    if conditions_basis is not None:
        estimate.summary_snapshot['conditions_fingerprint'] = conditions_basis
    estimate.document_analysis = meta["posted_analysis"] or {}
    if not pipeline and not estimate.order_id:
        estimate.order = Order.objects.create(name=estimate.name)
    elif not pipeline:
        estimate.order.name = estimate.name
        estimate.order.save(update_fields=["name", "updated_at"])
    estimate.save()
    line_model = TenderLine if pipeline else OrderLine
    kept, created, updated = [], [], []
    for index, (line, pk) in enumerate(zip(lines, line_ids)):
        if pk is None:
            created.append(line_model(estimate=estimate, sort_order=index, **line))
        else:
            obj = existing_lines[pk]
            obj.sort_order = index
            for field, value in line.items():
                setattr(obj, field, value)
            updated.append(obj)
            kept.append(pk)
    estimate.lines.exclude(pk__in=kept).delete()
    if updated:
        line_model.objects.bulk_update(updated, ['sort_order', *lines[0].keys()])
    if created:
        line_model.objects.bulk_create(created)
    meta["incomplete"] = not calculation_complete
    return estimate, None, meta


def economy_inputs(reduction, delivery):
    try:
        reduction = Decimal(str(reduction).replace(",", "."))
        delivery = Decimal(str(delivery).replace(" ", "").replace("\u00a0", "").replace("\u202f", "").replace(",", "."))
        if (not reduction.is_finite() or not delivery.is_finite() or
                not Decimal("0") <= reduction <= Decimal("100") or
                not Decimal("0") <= delivery <= Decimal("999999999999.99") or
                reduction != reduction.quantize(Decimal("0.01")) or
                delivery != delivery.quantize(Decimal("0.01"))):
            raise ValueError
        return reduction, delivery
    except (ValueError, TypeError, InvalidOperation):
        raise EstimateActionError("Проверьте снижение (0–100%) и доставку: не более двух знаков после запятой.")


def economy_editable(user, tender, estimate):
    from tender_selection.models import Tender
    # Working economics are hypothetical, not the recorded auction outcome.
    # Do not create an estimate implicitly for an archived or unsupported tender.
    if tender.outcome_status == Tender.OUTCOME_WON and estimate is not None and estimate.status == TenderEstimate.Status.FINALIZED:
        from tender_selection.models import TenderHistory
        if TenderHistory.objects.filter(tender_id=tender.pk).exclude(completion_snapshot={}).exists():
            return False
    return user.is_superuser and (estimate is not None or (
        tender.status != Tender.DISMISSED and tender.source != Tender.EAT))


def economy_revision(estimate):
    return f"{estimate.pk}:{estimate.updated_at.isoformat()}" if estimate is not None else "new"


def preview_tender_economy(user, tender_id, reduction_percent, russia_delivery, *, scenario_only=False, revision=None):
    from tender_selection.models import Tender
    from .models import TenderSettings
    if not user.is_superuser:
        raise EstimateActionError("Недостаточно прав.")
    reduction, delivery = economy_inputs(reduction_percent, russia_delivery)
    tender = Tender.objects.filter(pk=tender_id).first()
    if tender is None:
        raise EstimateActionError("Тендер не найден.")
    estimate = tender.estimates.only("id", "tender_id", "updated_at", "vat_rate_snapshot").order_by("-updated_at", "-pk").first()
    if not economy_editable(user, tender, estimate):
        raise EstimateActionError("Экономика этого расчёта недоступна для изменения.")
    if scenario_only and (estimate is None or revision != economy_revision(estimate)):
        raise EstimateActionError("Расчёт изменился. Обновите карточку.")
    if estimate is None:
        lines = []
        vat_rate = (TenderSettings.objects.first() or TenderSettings()).vat_rate
        freshness = "unknown"
    else:
        lines = list(estimate.lines.values("id", "commercial_item_id", "component_id",
                                           "name", "quantity", "nmck_unit", "material_unit",
                                           "application_unit", "logistics_unit", "group_key",
                                           "requirements"))
        vat_rate = estimate.vat_rate_snapshot
        from .input_freshness import estimate_input_status
        freshness = estimate_input_status(estimate, financial_only=scenario_only)["financial_state"]
    from .services import actual_sale_price
    if not scenario_only and estimate is not None and actual_sale_price(tender) is not None:
        reduction = estimate.reduction_percent
    calculated, summary = calculate_tender(lines, reduction, delivery, vat_rate,
                                          offer_total=None if scenario_only else actual_sale_price(tender))
    if scenario_only:
        # No product presentation, rendered HTML, market/risk reads or lock.
        from .services import route_cost_complete
        complete = bool(lines and freshness == "current" and all(
            row["quantity"] > 0 and route_cost_complete(row) and
            (values["nmck_total"] is None or row["nmck_unit"] > 0 or
             (row.get("requirements") or {}).get("card_edit", {}).get("nmck_known"))
            for row, values in zip(lines, calculated)
        ) and all(not group["is_incomplete"] for group in summary.get("groups", {}).values()))
        if not TenderEstimate.objects.filter(pk=estimate.pk, updated_at=estimate.updated_at).exists():
            raise EstimateActionError("Расчёт изменился. Обновите карточку.")
        return {"economy": {"complete": complete, "revision": economy_revision(estimate),
                            "offer": summary["rrp_total"],
                            "profit": summary["net_profit"] if complete else None,
                            "roi": summary["roi"] if complete and summary["all_expenses"] else None}}
    from .product_financials import compact_financial_preview
    preview = compact_financial_preview(
        user, tender, estimate, lines, calculated, summary, freshness,
        tender.max_price, reduction, delivery, vat_rate,
    )
    return {
        "reduction_percent": str(reduction),
        "russia_delivery": str(delivery),
        "summary": {key: str(value) if key != "groups" else value for key, value in summary.items()},
        **preview,
    }


@transaction.atomic
def save_tender_economy(user, tender_id, reduction_percent, russia_delivery, *, revision=None, include_display=False):
    from tender_selection.models import Tender
    from tender_selection.services import create_tender_estimate
    from .models import TenderSettings
    if not user.is_superuser:
        raise EstimateActionError("Недостаточно прав.")
    reduction, delivery = economy_inputs(reduction_percent, russia_delivery)
    tender = Tender.objects.select_for_update().filter(pk=tender_id).first()
    if tender is None:
        raise EstimateActionError("Тендер не найден.")
    estimate = tender.estimates.select_for_update().order_by("-updated_at", "-pk").first()
    if not economy_editable(user, tender, estimate):
        raise EstimateActionError("Экономика этого расчёта недоступна для изменения.")
    if revision is not None and revision != economy_revision(estimate):
        raise EstimateActionError("Расчёт изменился. Обновите карточку.")
    if estimate is None:
        estimate = TenderEstimate.objects.get(pk=create_tender_estimate(user, tender.pk)["estimate_id"])
        estimate.vat_rate_snapshot = (TenderSettings.objects.first() or TenderSettings()).vat_rate
    lines = list(estimate.lines.values("id", "commercial_item_id", "component_id", "name", "quantity", "nmck_unit", "material_unit", "application_unit",
                                      "logistics_unit", "group_key", "requirements"))
    from .services import actual_sale_price
    if tender.outcome_status == Tender.OUTCOME_WON and estimate is not None:
        reduction = estimate.reduction_percent
    calculated, summary = calculate_tender(lines, reduction, delivery, estimate.vat_rate_snapshot)
    old = estimate.summary_snapshot or {}
    estimate.summary_snapshot = {**old, **{key: value if key == "groups" else str(value) for key, value in summary.items()}}
    if "groups" not in summary:
        estimate.summary_snapshot.pop("groups", None)
    estimate.summary_snapshot["is_incomplete"] = old.get("is_incomplete", True)
    estimate.reduction_percent = reduction
    estimate.russia_delivery = delivery
    estimate.save(update_fields=["reduction_percent", "russia_delivery", "vat_rate_snapshot", "summary_snapshot", "updated_at"])
    result = {"saved": True, "estimate_id": estimate.pk, "revision": economy_revision(estimate),
            "reduction_percent": str(reduction), "russia_delivery": str(delivery),
            "summary": {key: str(value) if key != "groups" else value for key, value in summary.items()}}
    if include_display:
        from .services import actual_sale_price
        result["actual_result"] = actual_sale_price(tender) is not None
        if result["actual_result"]:
            calculated, summary = calculate_tender(lines, reduction, delivery, estimate.vat_rate_snapshot,
                                                   offer_total=actual_sale_price(tender))
        from .product_financials import compact_financial_preview
        from .input_freshness import estimate_input_status
        freshness = estimate_input_status(estimate, financial_only=True)["financial_state"]
        result.update(compact_financial_preview(user, tender, estimate, lines, calculated, summary,
            freshness, tender.max_price, reduction, delivery, estimate.vat_rate_snapshot))
    return result
