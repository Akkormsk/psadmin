import json
from uuid import uuid4

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from .actions import SUMMARY, delete_order, duplicate_order, price_payload, save_order, stored_line, stored_summary, visible_estimates
from .models import OrderEstimate


def _data(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError) as exc:
        raise ValidationError("Проверьте данные заказа.") from exc
    if not isinstance(data, dict):
        raise ValidationError("Проверьте данные заказа.")
    return data


@login_required
@require_safe
def page(request, pk=None):
    saved = visible_estimates(request.user).select_related("order")
    estimate = get_object_or_404(saved, pk=pk) if pk is not None else None
    if estimate:
        lines = [stored_line(estimate, line) for line in estimate.lines.all()]
        card = getattr(estimate.order, "workboard_card", None)
        board_url = None
        if card and (request.user.is_superuser or card.board.created_by_id == request.user.pk):
            board_url = reverse("workboard_task_detail", args=[card.pk])
        summary = stored_summary(estimate)
    else:
        card, board_url, summary, lines = None, None, {}, []
    initial = {
        "lines": lines, "request_key": str(uuid4()),
        "summary": summary,
        "coefficient": str(estimate.coefficient if estimate else OrderEstimate._meta.get_field("coefficient").default),
        "vat": str(estimate.vat_rate_snapshot if estimate else OrderEstimate._meta.get_field("vat_rate_snapshot").default),
        "delivery": str(estimate.russia_delivery if estimate else 0),
        "extra_expenses": str(estimate.extra_expenses if estimate else 0),
    }
    return render(request, "orders/page.html", {
        "estimate": estimate, "saved": saved.order_by("-updated_at", "-pk"), "initial": initial,
        "summary_fields": SUMMARY, "board_url": board_url, "has_card": bool(card),
    })


@login_required
@require_POST
def preview(request):
    try:
        _, _, prices, summary = price_payload(_data(request))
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
