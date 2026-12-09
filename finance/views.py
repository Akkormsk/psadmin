from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth import get_user_model
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from calendar import monthrange

from .forms import OrderRecordCreateForm
from .actions import FinanceActionError, _sync_open_manager_lines, _sync_open_period_expenses, create_order_record, delete_operating_expense, delete_order_record, manager_data as _manager_data, refresh_period as _refresh_period, save_manager_settings, save_operating_expenses, save_payroll_lines, set_financial_period_state, update_order_record
from .models import KpiTier, ManagerKpiRate, ManagerSettings
from .models import FinancialPeriod, OperatingExpense, PayrollLine, PeriodExpense
from payroll.models import OrderRecord
from django.db.models import Sum
from django.db.models import Case, IntegerField, Value, When
from decimal import Decimal


PRINTER_FIXED_SALARY = Decimal("90000")
PRINTER_ADVANCE = Decimal("45000")
PRINTER_LEAVE_DAY_RATE = Decimal("1000")


@login_required
def dashboard(request):
    current_period = timezone.localdate().strftime("%Y-%m")
    return redirect(f"/finance/calculation/?period={current_period}")


def _sync_open_printer_line(period):
    """Printer: 90k monthly fixed salary, 45k advance and 1k per leave day."""
    if period.is_closed:
        return
    line, created = PayrollLine.objects.get_or_create(
        period=period,
        manager=None,
        kind=PayrollLine.PRINTER,
        defaults={
            "name": "Печатник",
            "fixed_salary": PRINTER_FIXED_SALARY,
            "leave_shift_rate": PRINTER_LEAVE_DAY_RATE,
            "advance": PRINTER_ADVANCE,
        },
    )
    line.fixed_salary = PRINTER_FIXED_SALARY
    line.shift_rate = Decimal("0")
    line.leave_shift_rate = PRINTER_LEAVE_DAY_RATE
    if created:
        line.advance = PRINTER_ADVANCE
    line.save(update_fields=("fixed_salary", "shift_rate", "leave_shift_rate", "advance"))


def _base_salary(line, period):
    if line.kind == PayrollLine.PRINTER:
        year, month = map(int, period.code.split("-"))
        first_weekday, calendar_days = monthrange(year, month)
        workdays_in_month = Decimal(
            sum(1 for day_offset in range(calendar_days) if (first_weekday + day_offset) % 7 < 5)
        )
        leave_days = Decimal(min(line.leave_shifts, int(workdays_in_month)))
        worked_days = workdays_in_month - leave_days
        worked_part = line.fixed_salary * worked_days / workdays_in_month
        return (worked_part + leave_days * line.leave_shift_rate).quantize(Decimal("0.01"))
    return line.work_shifts * line.shift_rate + line.leave_shifts * line.leave_shift_rate


def _period_options(code):
    current_period = timezone.localdate().strftime("%Y-%m")
    period_codes = sorted(
        set(OrderRecord.objects.values_list("accounting_period", flat=True))
        | set(FinancialPeriod.objects.values_list("code", flat=True))
        | {code, current_period},
        reverse=True,
    )
    month_names = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
    return [(value, f"{month_names[int(value[5:]) - 1]} {value[:4]}") for value in period_codes]


def period_financials(code):
    """Свод «Прибыль компании» за период — для раздела «Финансовый учёт»."""
    period, _ = FinancialPeriod.objects.get_or_create(code=code)
    _, managers = _manager_data()
    _sync_open_manager_lines(period, managers)
    if not period.is_closed:
        _sync_open_printer_line(period)
        _sync_open_period_expenses(period)
        _refresh_period(period)
    manager_payroll = Decimal("0")
    for line in period.payroll_lines.filter(kind=PayrollLine.MANAGER):
        base = _base_salary(line, period)
        design_pay = line.design_amount * line.design_percent / Decimal("100")
        manager_payroll += base + line.kpi_bonus + design_pay - line.deductions
    order_total = OrderRecord.objects.filter(is_active=True, accounting_period=code).aggregate(total=Sum("gross_profit"))["total"] or Decimal("0")
    expense_total = period.expenses.filter(is_active=True).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    return {
        "period": period,
        "order_total": order_total,
        "manager_payroll": manager_payroll,
        "expense_total": expense_total,
        "company_profit": order_total - manager_payroll - expense_total,
    }


def _order_records(request, code):
    """Заказы за период с фильтром: админ видит все и может фильтровать по сотруднику."""
    is_admin = request.user.is_superuser
    records = OrderRecord.objects.filter(is_active=True, accounting_period=code).select_related(
        "manager", "manager__profile", "created_by", "created_by__profile"
    ).defer("manager__profile__avatar_data", "created_by__profile__avatar_data")
    order_managers = []
    selected_manager = ""
    if is_admin:
        order_managers = get_user_model().objects.filter(is_active=True, is_superuser=False).order_by("first_name", "last_name", "pk")
        selected_manager = request.GET.get("order_manager", "")
        if selected_manager.isdigit():
            records = records.filter(manager_id=int(selected_manager))
        else:
            selected_manager = ""
    else:
        records = records.filter(manager=request.user)
    return list(records.order_by("-created_at")), order_managers, selected_manager


@login_required
def calculation(request, order_form=None, open_order_modal=False, order_edit_form=None, open_order_edit_id=None):
    is_admin_view = request.user.is_superuser
    code = request.GET.get("period") or request.POST.get("period") or timezone.localdate().strftime("%Y-%m")
    period, _ = FinancialPeriod.objects.get_or_create(code=code)
    tiers, managers = _manager_data()
    _sync_open_manager_lines(period, managers)
    if not period.is_closed:
        _sync_open_printer_line(period)
    _sync_open_period_expenses(period)
    if request.method == "POST" and request.POST.get("action") == "reopen" and is_admin_view:
        set_financial_period_state(request.user, code, closed=False)
        return redirect(f"{request.path}?period={code}")
    if request.method == "POST" and request.POST.get("action") and not period.is_closed:
        editable_lines = period.payroll_lines.all() if is_admin_view else period.payroll_lines.filter(manager=request.user)
        editable_fields = (
            ("work_shifts", "leave_shifts", "fixed_salary", "deductions", "advance")
            if is_admin_view
            else ("work_shifts", "leave_shifts")
        )
        updates = []
        for line in editable_lines:
            update = {"line_id": line.pk}
            for field in editable_fields:
                value = request.POST.get(f"{field}_{line.pk}")
                if value is not None:
                    update[field] = value
            if len(update) > 1:
                updates.append(update)
        try:
            save_payroll_lines(request.user, code, updates)
        except FinanceActionError as exc:
            messages.error(request, str(exc))
            return redirect(f"{request.path}?period={code}")
        if request.POST.get("action") == "close" and is_admin_view:
            set_financial_period_state(request.user, code, closed=True)
        return redirect(f"{request.path}?period={code}")
    _refresh_period(period) if not period.is_closed else None
    lines = period.payroll_lines.order_by(
        Case(
            When(kind=PayrollLine.MANAGER, then=Value(0)),
            When(kind=PayrollLine.PRINTER, then=Value(1)),
            output_field=IntegerField(),
        ),
        "manager__managersettings__sort_order",
        "manager_id",
    )
    if not is_admin_view:
        lines = lines.filter(manager=request.user)
    for line in lines:
        base = _base_salary(line, period)
        fixed_salary = Decimal("0") if line.kind == PayrollLine.PRINTER else line.fixed_salary
        line.design_pay = line.design_amount * line.design_percent / Decimal("100")
        line.total = base + fixed_salary + line.kpi_bonus + line.design_pay - line.deductions
        line.balance = line.total - line.advance
        line.base_salary = base

    records, order_managers, selected_order_manager = _order_records(request, code)
    total_gross_profit = sum((record.gross_profit for record in records), Decimal("0"))
    if order_form is None:
        order_form = OrderRecordCreateForm(user=request.user)
    for record in records:
        record.edit_form = (
            order_edit_form
            if order_edit_form is not None and record.pk == open_order_edit_id
            else OrderRecordCreateForm(instance=record, user=request.user, prefix=f"edit-{record.pk}")
        )

    return render(request, "finance/calculation.html", {
        "period": period,
        "lines": lines,
        "period_options": _period_options(code),
        "is_admin_view": is_admin_view,
        "records": records,
        "order_managers": order_managers,
        "selected_order_manager": selected_order_manager,
        "total_gross_profit": total_gross_profit,
        "order_form": order_form,
        "open_order_modal": open_order_modal,
        "open_order_edit_id": open_order_edit_id,
    })


def _order_period(request):
    return request.POST.get("period") or request.GET.get("period") or timezone.localdate().strftime("%Y-%m")


@login_required
def orders_create(request):
    if request.method != "POST":
        return redirect("finance:calculation")
    form = OrderRecordCreateForm(request.POST, user=request.user)
    if form.is_valid():
        try:
            record = OrderRecord.objects.get(pk=create_order_record(request.user, request.POST)["order_record_id"])
        except FinanceActionError as error:
            form.add_error(None, str(error))
            return calculation(request, order_form=form, open_order_modal=True)
        messages.success(request, "Запись добавлена.")
        return redirect(f"{reverse('finance:calculation')}?period={record.accounting_period}")
    return calculation(request, order_form=form, open_order_modal=True)


@login_required
def orders_update(request, pk):
    records = OrderRecord.objects.filter(is_active=True)
    if not request.user.is_superuser:
        records = records.filter(manager=request.user)
    record = records.filter(pk=pk).first()
    if record is None or request.method != "POST":
        return redirect("finance:calculation")
    form = OrderRecordCreateForm(request.POST, instance=record, user=request.user, prefix=f"edit-{record.pk}")
    if form.is_valid():
        values = {name: form.cleaned_data[name] for name in form.fields}
        if values.get("manager") is not None:
            values["manager"] = values["manager"].pk
        try:
            record = OrderRecord.objects.get(pk=update_order_record(request.user, record.pk, values)["order_record_id"])
        except FinanceActionError as error:
            form.add_error(None, str(error))
            return calculation(request, order_edit_form=form, open_order_edit_id=record.pk)
        messages.success(request, "Запись сохранена.")
        return redirect(f"{reverse('finance:calculation')}?period={record.accounting_period}")
    return calculation(request, order_edit_form=form, open_order_edit_id=record.pk)


@login_required
def orders_delete(request, pk):
    if request.method == "POST":
        records = OrderRecord.objects.filter(pk=pk, is_active=True)
        if not request.user.is_superuser:
            records = records.filter(manager=request.user)
        record = records.first()
        if record:
            try:
                delete_order_record(request.user, record.pk)
            except FinanceActionError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, "Запись исключена.")
    return redirect(f"{reverse('finance:calculation')}?period={_order_period(request)}")


@login_required
@user_passes_test(lambda user: user.is_superuser)
def expenses(request):
    period_code = request.GET.get("period") or request.POST.get("period") or timezone.localdate().strftime("%Y-%m")
    period, _ = FinancialPeriod.objects.get_or_create(code=period_code)
    if request.method == "POST":
        delete_id = request.POST.get("delete_expense")
        if delete_id:
            try:
                delete_operating_expense(request.user, delete_id)
            except FinanceActionError:
                pass
            return redirect(f"{request.path}?period={period_code}")
        try:
            save_operating_expenses(request.user, {
                "updates": [{"id": expense.pk, "name": request.POST[f"name_{expense.pk}"],
                             "amount": request.POST.get(f"amount_{expense.pk}") or 0,
                             "is_active": f"active_{expense.pk}" in request.POST}
                            for expense in OperatingExpense.objects.all() if f"name_{expense.pk}" in request.POST],
                "new": {"name": request.POST.get("new_name", ""), "amount": request.POST.get("new_amount") or 0},
            })
        except FinanceActionError as error:
            messages.error(request, str(error))
        return redirect(f"{request.path}?period={period_code}")
    _sync_open_period_expenses(period)
    return render(request, "finance/expenses.html", {"period": period, "expenses": OperatingExpense.objects.all()})


@login_required
@user_passes_test(lambda user: user.is_superuser)
def manager_settings(request):
    tiers, managers = _manager_data()
    if request.method == "POST":
        submitted_order = [value for value in request.POST.get("employee_order", "").split(",") if value.isdigit()]
        entries = []
        for manager, settings, rates in managers:
            entries.append({"manager_id": manager.pk, "shift_rate": request.POST.get(f"shift_rate_{manager.pk}") or 0, "leave_shift_rate": request.POST.get(f"leave_rate_{manager.pk}") or 0, "design_percent": request.POST.get(f"design_percent_{manager.pk}") or 90, "kpi": {str(tier.pk): request.POST.get(f"kpi_{manager.pk}_{tier.pk}") or 0 for tier in tiers}})
        save_manager_settings(request.user, {"employee_order": [int(value) for value in submitted_order], "managers": entries})
        return redirect("finance:manager_settings")
    return render(request, "finance/manager_settings.html", {"tiers": tiers, "managers": managers})
