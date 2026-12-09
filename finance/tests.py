from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from payroll.models import OrderRecord

from .models import FinancialPeriod, KpiTier, ManagerKpiRate, ManagerSettings, PayrollLine
from .actions import delete_operating_expense, save_operating_expenses
from .views import _base_salary


class PrinterSalaryTests(TestCase):
    def test_full_salary_is_paid_when_there_are_no_leave_days(self):
        period = FinancialPeriod.objects.create(code="2026-08")
        line = PayrollLine.objects.create(
            period=period,
            kind=PayrollLine.PRINTER,
            name="Печатник",
            fixed_salary=Decimal("90000"),
            leave_shift_rate=Decimal("1000"),
        )

        self.assertEqual(_base_salary(line, period), Decimal("90000"))

    def test_leave_days_replace_full_salary_days(self):
        period = FinancialPeriod.objects.create(code="2026-08")
        line = PayrollLine.objects.create(
            period=period,
            kind=PayrollLine.PRINTER,
            name="Печатник",
            fixed_salary=Decimal("90000"),
            leave_shifts=8,
            leave_shift_rate=Decimal("1000"),
        )

        self.assertEqual(
            _base_salary(line, period),
            Decimal("63714.29"),
        )


class OperatingExpenseActionTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="expense-admin", password="password")

    def test_shared_expense_actions_preserve_period_ids_and_closed_values(self):
        open_period = FinancialPeriod.objects.create(code="2026-10")
        closed_period = FinancialPeriod.objects.create(code="2026-09", is_closed=True)
        from .views import period_financials
        from .actions import FinanceActionError
        baseline = period_financials(open_period.code)["expense_total"]
        created = save_operating_expenses(self.admin, {"new": {"name": "Тестовый расход", "amount": "10000"}})
        with self.assertRaises(FinanceActionError):
            save_operating_expenses(self.admin, {"new": {"name": "Тестовый расход", "amount": "1"}})
        expense_id = created["created_id"]
        original = open_period.expenses.get(template_id=expense_id)
        self.assertEqual(original.amount, Decimal("10000"))
        save_operating_expenses(self.admin, {"updates": [{"id": expense_id, "name": "Тестовый расход — уточнён", "amount": "12000"}]})
        self.assertEqual(open_period.expenses.get(template_id=expense_id).amount, Decimal("12000"))
        from .models import PeriodExpense
        closed = PeriodExpense.objects.create(period=closed_period, template_id=expense_id, name="Тестовый расход — уточнён", amount="12000")
        delete_operating_expense(self.admin, expense_id)
        original.refresh_from_db(); closed.refresh_from_db()
        self.assertFalse(original.is_active)
        self.assertTrue(closed.is_active)
        self.assertEqual(closed.template_id, expense_id)
        self.assertEqual(closed.amount, Decimal("12000"))
        self.assertEqual(period_financials(open_period.code)["expense_total"], baseline)
        save_operating_expenses(self.admin, {"updates": [{"id": expense_id, "is_active": True, "amount": "13000"}]})
        original.refresh_from_db(); closed.refresh_from_db()
        self.assertTrue(original.is_active)
        self.assertEqual(original.amount, Decimal("13000"))
        self.assertEqual(closed.amount, Decimal("12000"))
        self.assertEqual(open_period.expenses.get(template_id=expense_id).pk, original.pk)
        self.assertEqual(period_financials(open_period.code)["expense_total"], baseline + Decimal("13000"))


class CalculationPeriodOptionsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="test-password",
        )
        self.client.force_login(self.user)

    @patch("finance.views.timezone.localdate", return_value=date(2026, 8, 19))
    def test_current_period_remains_available_when_viewing_previous_month(self, _localdate):
        response = self.client.get(reverse("finance:calculation"), {"period": "2026-07"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="2026-08"')
        self.assertContains(response, '<option value="2026-07" selected')

    @patch("finance.views.timezone.localdate", return_value=date(2026, 8, 19))
    def test_existing_period_without_orders_remains_available(self, _localdate):
        FinancialPeriod.objects.create(code="2026-06")

        response = self.client.get(reverse("finance:calculation"), {"period": "2026-07"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="2026-06"')


class PersonalFinanceTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(
            username="manager",
            first_name="Ирина",
            last_name="Менеджер",
            password="test-password",
        )
        self.other_manager = user_model.objects.create_user(
            username="other",
            first_name="Павел",
            last_name="Другой",
            password="test-password",
        )
        ManagerSettings.objects.filter(user=self.manager).update(shift_rate="1000", leave_shift_rate="500")
        ManagerSettings.objects.filter(user=self.other_manager).update(shift_rate="2000", leave_shift_rate="1000")
        for threshold in (0, 100000, 200000, 300000):
            tier = KpiTier.objects.create(threshold=threshold)
            ManagerKpiRate.objects.create(manager=self.manager, tier=tier, percent="15")
            ManagerKpiRate.objects.create(manager=self.other_manager, tier=tier, percent="10")
        OrderRecord.objects.create(
            order_number="1001",
            gross_profit="200000",
            record_type=OrderRecord.RECORD_ORDER,
            accounting_period="2026-08",
            manager=self.manager,
            created_by=self.manager,
        )
        OrderRecord.objects.create(
            order_number="1002",
            gross_profit="10000",
            record_type=OrderRecord.RECORD_DESIGN,
            accounting_period="2026-08",
            manager=self.manager,
            created_by=self.manager,
        )
        self.client.force_login(self.manager)

    def test_manager_sees_only_own_automatically_calculated_payroll(self):
        response = self.client.get(reverse("finance:calculation"), {"period": "2026-08"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ирина Менеджер")
        self.assertNotContains(response, "Павел Другой")
        self.assertNotContains(response, "Прибыль компании")
        line = PayrollLine.objects.get(period__code="2026-08", manager=self.manager)
        self.assertEqual(line.order_profit, 200000)
        self.assertEqual(line.kpi_bonus, 30000)
        self.assertEqual(line.design_amount, 10000)
        self.assertEqual(line.design_percent, 90)
        rendered_line = response.context["lines"][0]
        self.assertEqual(rendered_line.design_pay, 9000)
        self.assertEqual(rendered_line.total, 39000)
        self.assertNotContains(response, f'name="design_amount_{line.pk}"')

    def test_manager_can_change_only_own_shift_counts(self):
        self.client.get(reverse("finance:calculation"), {"period": "2026-08"})
        own_line = PayrollLine.objects.get(period__code="2026-08", manager=self.manager)
        other_line = PayrollLine.objects.get(period__code="2026-08", manager=self.other_manager)
        own_line.deductions = 700
        own_line.advance = 5000
        own_line.save(update_fields=("deductions", "advance"))

        self.client.post(
            reverse("finance:calculation"),
            {
                "period": "2026-08",
                "action": "close",
                f"work_shifts_{own_line.pk}": "12",
                f"leave_shifts_{own_line.pk}": "2",
                f"deductions_{own_line.pk}": "0",
                f"advance_{own_line.pk}": "0",
                f"work_shifts_{other_line.pk}": "31",
            },
        )

        own_line.refresh_from_db()
        other_line.refresh_from_db()
        self.assertEqual(own_line.work_shifts, 12)
        self.assertEqual(own_line.leave_shifts, 2)
        self.assertEqual(own_line.deductions, 700)
        self.assertEqual(own_line.advance, 5000)
        self.assertEqual(other_line.work_shifts, 0)
        self.assertFalse(own_line.period.is_closed)

    def test_admin_can_reorder_employees_and_set_design_percent(self):
        admin = get_user_model().objects.create_superuser(username="finance-admin", password="test-password")
        self.client.force_login(admin)

        response = self.client.post(
            reverse("finance:manager_settings"),
            {
                "employee_order": f"{self.other_manager.pk},{self.manager.pk}",
                f"shift_rate_{self.manager.pk}": "1000",
                f"leave_rate_{self.manager.pk}": "500",
                f"design_percent_{self.manager.pk}": "80",
                f"shift_rate_{self.other_manager.pk}": "2000",
                f"leave_rate_{self.other_manager.pk}": "1000",
                f"design_percent_{self.other_manager.pk}": "75",
            },
        )

        self.assertRedirects(response, reverse("finance:manager_settings"))
        manager_settings = ManagerSettings.objects.get(user=self.manager)
        other_settings = ManagerSettings.objects.get(user=self.other_manager)
        self.assertEqual(manager_settings.design_percent, 80)
        self.assertEqual(other_settings.design_percent, 75)
        self.assertLess(other_settings.sort_order, manager_settings.sort_order)

        calculation = self.client.get(reverse("finance:calculation"), {"period": "2026-08"})
        lines = list(calculation.context["lines"])
        self.assertEqual([line.manager_id for line in lines[:2]], [self.other_manager.pk, self.manager.pk])
        self.assertEqual(lines[-1].kind, PayrollLine.PRINTER)


class OrderRecordsOnSalaryPageTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(username="admin", password="password")
        self.manager = user_model.objects.create_user(
            username="manager", first_name="Ирина", last_name="Иванова", password="password"
        )
        self.other_manager = user_model.objects.create_user(
            username="other-manager", first_name="Ольга", last_name="Королева", password="password"
        )
        self.manager_record = OrderRecord.objects.create(
            order_number="1001", gross_profit="150000.00", accounting_period="2026-04",
            manager=self.manager, created_by=self.manager,
        )
        self.other_record = OrderRecord.objects.create(
            order_number="1002", gross_profit="250000.00", accounting_period="2026-04",
            manager=self.other_manager, created_by=self.other_manager,
        )

    def test_manager_sees_only_own_records_on_salary_page(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("finance:calculation"), {"period": "2026-04"})
        self.assertContains(response, "1001")
        self.assertNotContains(response, "1002")
        self.assertEqual(response.context["total_gross_profit"], Decimal("150000.00"))

    def test_admin_sees_all_and_can_filter_by_manager(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("finance:calculation"), {"period": "2026-04", "order_manager": self.manager.pk}
        )
        self.assertContains(response, "1001")
        self.assertNotContains(response, "1002")
        self.assertContains(response, "Ирина Иванова")

    def test_manager_creates_design_record(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse("finance:orders_create"), {
            "record_type": OrderRecord.RECORD_DESIGN, "order_number": "макет вывески",
            "gross_profit": "12000", "accounting_period": "2026-08", "period": "2026-08",
        })
        self.assertEqual(response.status_code, 302)
        record = OrderRecord.objects.get(order_number="макет вывески")
        self.assertEqual(record.record_type, OrderRecord.RECORD_DESIGN)
        self.assertEqual(record.manager, self.manager)

    def test_order_number_must_be_numeric(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse("finance:orders_create"), {
            "record_type": OrderRecord.RECORD_ORDER, "order_number": "заказ без номера",
            "gross_profit": "12000", "accounting_period": "2026-08", "period": "2026-08",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Номер заказа должен содержать только цифры")
        self.assertFalse(OrderRecord.objects.filter(order_number="заказ без номера").exists())

    def test_admin_assigns_manager_on_create(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("finance:orders_create"), {
            "record_type": OrderRecord.RECORD_ORDER, "order_number": "5005",
            "gross_profit": "9000", "accounting_period": "2026-08", "period": "2026-08",
            "manager": self.other_manager.pk,
        })
        self.assertEqual(OrderRecord.objects.get(order_number="5005").manager, self.other_manager)

    def test_manager_cannot_edit_another_managers_record(self):
        self.client.force_login(self.manager)
        self.client.post(reverse("finance:orders_update", args=[self.other_record.pk]), {
            f"edit-{self.other_record.pk}-record_type": OrderRecord.RECORD_ORDER,
            f"edit-{self.other_record.pk}-order_number": "9999",
            f"edit-{self.other_record.pk}-gross_profit": "1",
            f"edit-{self.other_record.pk}-accounting_period": "2026-08",
        })
        self.other_record.refresh_from_db()
        self.assertEqual(self.other_record.order_number, "1002")

    def test_admin_can_delete_any_record(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("finance:orders_delete", args=[self.manager_record.pk]), {"period": "2026-04"}
        )
        self.assertEqual(response.status_code, 302)
        self.manager_record.refresh_from_db()
        self.assertFalse(self.manager_record.is_active)
        self.assertEqual(self.manager_record.gross_profit, Decimal("150000.00"))
        from .views import period_financials
        self.assertEqual(period_financials("2026-04")["order_total"], Decimal("250000.00"))

    def test_closed_period_rejects_record_changes_and_retains_identity(self):
        from .actions import FinanceActionError, create_order_record, update_order_record, delete_order_record, set_financial_period_state
        set_financial_period_state(self.admin, "2026-04", closed=True)
        data = {"record_type": OrderRecord.RECORD_ORDER, "order_number": "5005",
                "gross_profit": "1", "accounting_period": "2026-04", "manager": self.manager.pk}
        for method, args in ((create_order_record, (data,)),
                             (update_order_record, (self.manager_record.pk, data | {"accounting_period": "2026-08"})),
                             (delete_order_record, (self.manager_record.pk,))):
            with self.assertRaises(FinanceActionError):
                method(self.admin, *args)
        self.manager_record.refresh_from_db()
        self.assertTrue(self.manager_record.is_active)
        self.assertEqual(self.manager_record.accounting_period, "2026-04")
        self.assertEqual(self.manager_record.gross_profit, Decimal("150000.00"))
