"""Tender results: durable snapshots in the canonical history."""
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.utils import timezone
from .models import Tender, TenderHistory

LABELS = (("offer", "Цена продажи"), ("purchase", "Себестоимость товаров"),
          ("delivery", "Общая доставка"), ("vat", "НДС"), ("expenses", "Всего расходов"),
          ("profit", "Чистая прибыль"), ("roi", "ROI"))


def number(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def serialize(value):
    return str(value) if value is not None else None


def _history_for_write(tender):
    history = TenderHistory.objects.select_for_update().filter(tender_id=tender.pk).first()
    if history is None:
        from .history import sync_tenders
        sync_tenders([tender.pk])
        history = TenderHistory.objects.select_for_update().get(tender_id=tender.pk)
    return history


def estimate_snapshot(estimate, tender, *, actual=False):
    from tenders.services import calculate_tender, actual_sale_price, route_cost_complete
    from tenders.input_freshness import estimate_input_status
    from tenders.models import TenderSettings
    fields = ("id", "commercial_item_id", "component_id", "name", "quantity", "nmck_unit",
              "material_unit", "application_unit", "logistics_unit", "group_key", "requirements")
    lines = list(estimate.lines.filter(is_active=True).values(*fields))
    price = actual_sale_price(tender) if actual else None
    calculated, totals = calculate_tender(lines, estimate.reduction_percent, estimate.russia_delivery,
                                         estimate.vat_rate_snapshot, offer_total=price)
    complete = bool(lines and not (estimate.summary_snapshot or {}).get("is_incomplete", True)
                    and estimate_input_status(estimate, financial_only=True)["financial_state"] == "current"
                    and all(row["quantity"] > 0 and route_cost_complete(row) and
                            (values["nmck_total"] is None or row["nmck_unit"] > 0 or
                             (row.get("requirements") or {}).get("card_edit", {}).get("nmck_known"))
                            for row, values in zip(lines, calculated))
                    and all(not group["is_incomplete"] for group in totals.get("groups", {}).values())
                    and (not actual or (price is not None and totals["rrp_total"] == price)))
    values = {"offer": price if actual else totals["rrp_total"],
              "purchase": totals["purchase_total"] if complete else None,
              "delivery": estimate.russia_delivery,
              "vat": totals["vat"] if complete else None,
              "expenses": totals["all_expenses"] if complete else None,
              "profit": totals["net_profit"] if complete else None,
              "roi": totals["roi"] if complete and totals["all_expenses"] else None}
    settings = TenderSettings.objects.first() or TenderSettings()
    return {**{key: serialize(value) for key, value in values.items()},
            "complete": complete, "at": timezone.now().isoformat(), "estimate_id": estimate.pk,
            "reduction": serialize(tender.contract_reduction_percent if actual else estimate.reduction_percent),
            "vat_rate": serialize(estimate.vat_rate_snapshot),
            "target_roi": serialize(settings.roi_good_percent), "min_roi": serialize(settings.roi_thin_percent),
            "forecast": serialize(tender.market_forecast_percent),
            "forecast_sample_count": tender.market_forecast_sample_count,
            "risk": (tender.risk_assessment or {}).get("risk_level")}


def capture_participation(estimate, tender):
    """Caller holds tender lock. Never reconstruct a historical plan from current costs."""
    history = _history_for_write(tender)
    if not history.participation_snapshot:
        history.participation_snapshot = estimate_snapshot(estimate, tender)
        history.save(update_fields=["participation_snapshot"])


@transaction.atomic
def save_result_comment(user, tender_id, comment):
    from .services import _require_tender_admin
    _require_tender_admin(user)
    tender = Tender.objects.select_for_update().filter(pk=tender_id).first()
    if tender is None:
        raise ValueError("Тендер не найден")
    if not isinstance(comment, str) or len(comment) > 5000:
        raise ValueError("Комментарий должен содержать не более 5000 символов")
    history = _history_for_write(tender)
    history.result_comment = comment.strip()
    history.save(update_fields=["result_comment"])
    return {"tender_id": tender.pk, "saved": True}


@transaction.atomic
def complete_tender_result(user, tender_id):
    from .services import _require_tender_admin, archive_tender
    _require_tender_admin(user)
    tender = Tender.objects.select_for_update().filter(pk=tender_id).first()
    if tender is None or tender.outcome_status != Tender.OUTCOME_WON:
        raise ValueError("Завершить можно только выигранный тендер")
    history = _history_for_write(tender)
    if history.completion_snapshot:
        return {"tender_id": tender.pk, "completed": True}
    if tender.status == Tender.DISMISSED:
        raise ValueError("Сначала верните тендер из архива")
    estimate = tender.estimates.select_for_update().order_by("-updated_at", "-pk").first()
    if estimate is None:
        raise ValueError("Расчёт не найден")
    snapshot = estimate_snapshot(estimate, tender, actual=True)
    if not snapshot["complete"]:
        raise ValueError("Подтвердите цену контракта и заполните актуальные расходы в Товарах")
    history.completion_snapshot = snapshot
    history.save(update_fields=["completion_snapshot"])
    from tenders.models import TenderEstimate
    estimate.status = TenderEstimate.Status.FINALIZED
    estimate.save(update_fields=["status", "updated_at"])
    archive_tender(tender)
    return {"tender_id": tender.pk, "completed": True}


def winner_scenario(price, purchase, delivery, vat_rate, target_roi):
    from tenders.services import economy_amounts
    price, purchase, delivery, vat_rate, target_roi = map(number, (price, purchase, delivery, vat_rate, target_roi))
    if price is None or price <= 0 or vat_rate is None or target_roi is None or target_roi < 0:
        return None
    maximum_expenses = price / (1 + target_roi / 100)
    maximum_cost = maximum_expenses - price * vat_rate / 100
    if maximum_cost < 0:
        return None
    hypothetical = economy_amounts(price, purchase, delivery, vat_rate) if purchase is not None and delivery is not None else {}
    return {"price": price, "target_roi": target_roi, "vat_rate": vat_rate,
            "cost": maximum_cost.quantize(Decimal(".01")),
            "profit": (price - maximum_expenses).quantize(Decimal(".01")),
            "our_profit": hypothetical.get("net_profit"), "our_roi": hypothetical.get("roi")}


def result_context(tender, estimate, economy, settings, forecast_stat, protocol):
    history = TenderHistory.objects.filter(tender_id=tender.pk).first()
    plan = history.participation_snapshot if history else {}
    final = history.completion_snapshot if history else {}
    current = {key: economy.get(key) for key, _ in LABELS}
    if not economy.get("complete"):
        for key in ("purchase", "vat", "expenses", "profit", "roi"):
            current[key] = None
    if tender.outcome_status == Tender.OUTCOME_WON and tender.contract_price is None:
        for key in ("offer", "vat", "expenses", "profit", "roi"):
            current[key] = None
    right = final or current
    rows = [{"label": label, "key": key, "plan": number(plan.get(key)), "current": number(right.get(key))}
            for key, label in LABELS]
    old, new = number(plan.get("profit")), number(right.get("profit"))
    ours = (protocol or {}).get("ours") or {}
    market = ("Нет данных" if forecast_stat is None else
              "Не используется в прогнозе" if not forecast_stat.forecast_included or forecast_stat.shared_purchase or forecast_stat.law != "fz44" or forecast_stat.discount_pct is None else
              "В базе рыночного прогноза")
    baseline = plan if plan.get("complete") else current
    scenario = winner_scenario(tender.contract_price, baseline.get("purchase"), baseline.get("delivery"),
                               plan.get("vat_rate") if plan.get("complete") else estimate.vat_rate_snapshot if estimate else None, settings.roi_good_percent) if tender.outcome_status == Tender.OUTCOME_LOST and not ours.get("rejected") else None
    forecast_rows = []
    for label, value, kind in (("Прогноз", tender.market_forecast_percent, "market"),
                               ("Наш план", plan.get("reduction"), "plan"),
                               ("Факт", tender.contract_reduction_percent, "actual")):
        value = number(value)
        if value is not None:
            forecast_rows.append({"label": label, "value": value, "kind": kind,
                                  "width": format(max(Decimal(0), min(Decimal(100), value)), "f")})
    return {"plan": plan, "final": final, "rows": rows, "forecast_rows": forecast_rows, "delta": new-old if old is not None and new is not None else None,
            "comment": history.result_comment if history else "", "market": market, "scenario": scenario,
            "finance_update": {**current, "complete": economy.get("complete"), "actual_price": tender.contract_price if tender.outcome_status == Tender.OUTCOME_WON else None},
            "can_complete": bool(tender.outcome_status == Tender.OUTCOME_WON and tender.status != Tender.DISMISSED
                                 and not final and tender.contract_price is not None and economy.get("complete")),
            "our_rank": ours.get("rank") if not ours.get("rejected") else None,
            "participants": (protocol or {}).get("applications_total") or (forecast_stat.participants_count if forecast_stat else None)}
