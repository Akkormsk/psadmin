import json
from decimal import Decimal, DecimalException
from uuid import uuid4

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from .actions import delete_order, duplicate_order, price_payload, save_order, stored_line, stored_summary, visible_estimates
from .models import OrderEstimate


def _data(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError) as exc:
        raise ValidationError("Проверьте данные заказа.") from exc
    if not isinstance(data, dict):
        raise ValidationError("Проверьте данные заказа.")
    return data


def _amount(value):
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    except (DecimalException, ValueError, TypeError):
        return None


def _display_summary(summary, *, delivery, extra, product_cost=None):
    # Add presentation fields only; historical amounts are not recalculated.
    delivery, extra = _amount(delivery), _amount(extra)
    result = dict(summary)
    if "product_cost" not in result:
        result["product_cost"] = product_cost
    result["expense_total"] = (
        f"{delivery + extra:.2f}" if delivery is not None and extra is not None else None
    )
    return result


def _format_amount(value):
    amount = _amount(value)
    return "—" if amount is None else f"{amount:,.2f}".replace(",", "\u00a0").replace(".", ",")


def _saved_row(item):
    summary = stored_summary(item)
    profit = _amount(summary.get("profit"))
    return {
        "item": item,
        "in_work": bool(item.order_id and getattr(item.order, "workboard_card", None)),
        "sale": _format_amount(summary.get("sale_total")),
        "profit": _format_amount(summary.get("profit")),
        "profit_sign": "positive" if profit is not None and profit > 0 else
                       "negative" if profit is not None and profit < 0 else "",
    }


@login_required
@require_safe
def page(request, pk=None):
    saved = visible_estimates(request.user).select_related("order__workboard_card__board")
    estimate = get_object_or_404(saved, pk=pk) if pk is not None else None
    if estimate:
        lines = [stored_line(estimate, line) for line in estimate.lines.filter(is_active=True)]
        card = getattr(estimate.order, "workboard_card", None)
        board_url = None
        if card and card.board.created_by_id == request.user.pk:
            board_url = reverse("workboard_task_detail", args=[card.pk])
        summary = _display_summary(
            stored_summary(estimate), delivery=estimate.russia_delivery, extra=estimate.extra_expenses,
            product_cost=estimate.summary_snapshot.get("purchase_total") if estimate.legacy_pricing else None,
        )
    else:
        card, board_url, summary, lines = None, None, _display_summary({}, delivery=0, extra=0), []
    initial = {
        "lines": lines, "request_key": str(uuid4()),
        "revision": estimate.updated_at.isoformat() if estimate else None,
        "summary": summary,
        "coefficient": str(estimate.coefficient if estimate else OrderEstimate._meta.get_field("coefficient").default),
        "vat": str(estimate.vat_rate_snapshot if estimate else OrderEstimate._meta.get_field("vat_rate_snapshot").default),
        "delivery": str(estimate.russia_delivery if estimate else 0),
        "extra_expenses": str(estimate.extra_expenses if estimate else 0),
    }
    return render(request, "orders/page.html", {
        "estimate": estimate, "saved_rows": [_saved_row(item) for item in saved.order_by("-updated_at", "-pk")],
        "initial": initial, "board_url": board_url, "has_card": bool(card),
    })


@login_required
@require_POST
def preview(request):
    try:
        values, _, prices, summary = price_payload(_data(request))
        summary = _display_summary(summary, delivery=values["russia_delivery"], extra=values["extra_expenses"])
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    return JsonResponse({"prices": prices, "summary": summary})


@login_required
@require_POST
def save(request, pk=None):
    try:
        data = _data(request)
        estimate = save_order(request.user, data, pk, send_to_board=data.get("send_to_board") is True)
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    except OrderEstimate.DoesNotExist:
        return JsonResponse({"error": "Заказ не найден."}, status=404)
    return JsonResponse({"url": reverse("orders:detail", args=[estimate.pk])})


@login_required
@require_POST
def copy(request, pk):
    get_object_or_404(visible_estimates(request.user), pk=pk)
    return redirect("orders:detail", pk=duplicate_order(request.user, pk).pk)


@login_required
@require_POST
def delete(request, pk):
    from django.contrib import messages

    get_object_or_404(visible_estimates(request.user), pk=pk)
    try:
        delete_order(request.user, pk)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("orders:detail", pk=pk)
    return redirect("orders:home")


@login_required
@require_safe
def old_home(request):
    return redirect("orders:home")


@login_required
@require_safe
def old_detail(request, pk, *, original=False):
    column = "legacy_calculation_id" if original else "pk"
    estimate = get_object_or_404(visible_estimates(request.user), **{column: pk})
    return redirect("orders:detail", pk=estimate.pk)
