import json
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .actions import bulk_estimates, save_estimate
from .models import CalculatorSettings, Estimate, EstimateGroup, PriceItem
from .services import calculate_sheet_estimate


class SheetCalculatorTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="calculator-manager", password="password")
        self.item = PriceItem.objects.create(category="paper", name="Тестовая бумага", unit_name="лист", unit_price="10.00")

    def test_manager_can_open_and_save_estimate(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("calculator_home")), "Листовая печать")
        response = self.client.post(reverse("calculator_home"), {"name": "Визитки", "comment": "Матовая бумага", "product_quantity": 100, "work_hours": "1.5", "lines_json": json.dumps([{"category": "paper", "item_id": self.item.pk, "quantity": 25, "custom": False}])})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Estimate.objects.get().lines.count(), 1)
        self.assertEqual(Estimate.objects.get().comment, "Матовая бумага")
        self.assertContains(self.client.get(reverse("calculator_home")), "Матовая бумага")

    def test_shared_save_estimate_persists_the_same_calculation_without_http(self):
        result = save_estimate(self.user, {
            "name": "Визитки для клиента",
            "comment": "Матовая бумага",
            "product_quantity": 100,
            "work_hours": "1.5",
            "lines": [{"category": "paper", "item_id": self.item.pk, "quantity": 25, "custom": False}],
        })

        estimate = Estimate.objects.get(pk=result["estimate_id"])
        self.assertEqual(estimate.name, "Визитки для клиента")
        self.assertEqual(estimate.lines.count(), 1)

    def test_manager_can_delete_own_estimate(self):
        estimate = Estimate.objects.create(owner=self.user, name="Удалить")
        self.client.force_login(self.user)

        response = self.client.post(reverse("calculator_estimate_delete", args=[estimate.pk]))

        self.assertRedirects(response, reverse("calculator_home"))
        self.assertFalse(Estimate.objects.filter(pk=estimate.pk).exists())

    def test_bulk_grouping_names_estimates_and_shows_their_total(self):
        first = Estimate.objects.create(owner=self.user, name="Буклет", summary_snapshot={"standard": "120.00"})
        second = Estimate.objects.create(owner=self.user, name="Листовка", summary_snapshot={"standard": "80.00"})
        self.client.force_login(self.user)

        response = self.client.post(reverse("calculator_estimates_bulk"), {
            "action": "group", "name": "Весенняя кампания", "estimate_ids": [first.pk, second.pk],
        })

        self.assertRedirects(response, f"{reverse('calculator_home')}?calculator=sheet")
        group = EstimateGroup.objects.get(owner=self.user, name="Весенняя кампания")
        self.assertCountEqual(group.estimates.values_list("pk", flat=True), [first.pk, second.pk])
        page = self.client.get(reverse("calculator_home"))
        self.assertContains(page, "Весенняя кампания")
        self.assertContains(page, "200.00")

    def test_bulk_grouping_uses_the_shared_business_action(self):
        first = Estimate.objects.create(owner=self.user, name="Буклет")
        second = Estimate.objects.create(owner=self.user, name="Листовка")

        result = bulk_estimates(self.user, {
            "action": "group", "name": "Весенняя кампания", "estimate_ids": [first.pk, second.pk],
        })

        self.assertEqual(result["changed"], 2)
        self.assertCountEqual(
            EstimateGroup.objects.get(owner=self.user, name="Весенняя кампания").estimates.values_list("pk", flat=True),
            [first.pk, second.pk],
        )

    def test_sheet_setup_fee_is_fixed_and_small_runs_are_monotonic(self):
        settings = CalculatorSettings(sheet_setup_fee=Decimal("500"))
        previous = Decimal("0")
        for n in (1, 2, 3, 5, 10, 100):
            lines = [
                {"category": "paper", "quantity": Decimal(n), "unit_price": Decimal("12")},
                {"category": "xerox", "quantity": Decimal(n), "unit_price": Decimal("17.168")},
            ]
            result = calculate_sheet_estimate(lines, n, Decimal("1"), settings)
            expected = Decimal(n) * Decimal("29.168") * 2 + Decimal("825") + Decimal("500")
            self.assertEqual(result["standard"], expected)
            self.assertEqual(result["setup_fee"], Decimal("500"))
            self.assertEqual(result["small_run_coefficient"], Decimal("1"))
            self.assertEqual(result["cost_price"], Decimal(n) * Decimal("29.168") + Decimal("550"))
            self.assertEqual(result["regular"], expected * Decimal("0.9"))
            self.assertEqual(result["unit_standard"], expected / n)
            self.assertGreater(result["standard"], previous)
            previous = result["standard"]
        no_paper = calculate_sheet_estimate([], 1, Decimal("1"), settings)
        self.assertEqual(no_paper["setup_fee"], Decimal("0"))
        self.assertEqual(no_paper["standard"], Decimal("825"))

    def test_sheet_setup_fee_is_configurable_and_saved_in_snapshot(self):
        settings, _ = CalculatorSettings.objects.update_or_create(pk=1, defaults={"sheet_setup_fee": Decimal("650")})
        result = save_estimate(self.user, {
            "name": "Запуск", "product_quantity": 2, "work_hours": "0",
            "lines": [{"category": "paper", "item_id": self.item.pk, "quantity": 2}],
        })
        estimate = Estimate.objects.get(pk=result["estimate_id"])
        self.assertEqual(Decimal(result["summary"]["standard"]), Decimal("690"))
        self.assertEqual(Decimal(estimate.settings_snapshot["sheet_setup_fee"]), Decimal("650"))
        self.assertEqual(Decimal(estimate.summary_snapshot["setup_fee"]), Decimal("650"))
        admin = get_user_model().objects.create_superuser(username="setup-admin", password="password")
        self.client.force_login(admin)
        page = self.client.get(reverse("calculator_home"))
        self.assertContains(page, "Настройки калькулятора")
        self.assertContains(page, "Запуск заказа (включён в цену)")
        self.assertContains(self.client.get(reverse("admin:calculator_calculatorsettings_change", args=[settings.pk])), "sheet_setup_fee")

    def test_wide_calculator_uses_its_formula(self):
        settings = CalculatorSettings.objects.create(hourly_rate=Decimal("550"))
        lines = [
            {"category": PriceItem.CATEGORY_WIDE_PAPER, "quantity": Decimal("0.7"), "unit_price": Decimal("85.80")},
            {"category": PriceItem.CATEGORY_WIDE_PRINT, "quantity": Decimal("0.7"), "unit_price": Decimal("42.00")},
        ]

        result = calculate_sheet_estimate(lines, 5, Decimal("0.5"), settings, Estimate.TYPE_WIDE)

        material = Decimal("89.46")
        coefficient = Decimal("1") + Decimal("1") / Decimal("0.7")
        self.assertEqual(result["cost_price"], material + Decimal("275"))
        self.assertEqual(result["standard"], material * Decimal("2") * coefficient + Decimal("550"))

    def test_manager_can_save_wide_estimate(self):
        item = PriceItem.objects.create(category=PriceItem.CATEGORY_WIDE_PAPER, name="Рулон", unit_name="пм", unit_price="13.72")
        self.client.force_login(self.user)

        response = self.client.post(reverse("calculator_home"), {
            "calculator_type": Estimate.TYPE_WIDE,
            "name": "Чертежи",
            "product_quantity": 5,
            "work_hours": "0.5",
            "lines_json": json.dumps([{"category": PriceItem.CATEGORY_WIDE_PAPER, "item_id": item.pk, "quantity": 2, "custom": False}]),
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Estimate.objects.get().calculator_type, Estimate.TYPE_WIDE)

    def test_canon_catalog_uses_manual_other_option_and_explicit_order(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("calculator_home"), {"calculator": Estimate.TYPE_WIDE})

        self.assertContains(response, "Плоттер Canon")
        self.assertFalse(PriceItem.objects.filter(category=PriceItem.CATEGORY_WIDE_PAPER, name="Другое").exists())
        ordered = list(PriceItem.objects.filter(category=PriceItem.CATEGORY_WIDE_PAPER).values_list("sort_order", flat=True))
        self.assertEqual(ordered, sorted(ordered))

    def test_saved_estimates_are_filtered_by_current_calculator(self):
        sheet = Estimate.objects.create(owner=self.user, name="Листовой", calculator_type=Estimate.TYPE_SHEET)
        wide = Estimate.objects.create(owner=self.user, name="Canon", calculator_type=Estimate.TYPE_WIDE)
        self.client.force_login(self.user)

        response = self.client.get(reverse("calculator_home"), {"calculator": Estimate.TYPE_WIDE})

        self.assertContains(response, wide.name)
        self.assertNotContains(response, sheet.name)

    def test_switch_link_from_saved_estimate_points_to_calculator_home(self):
        estimate = Estimate.objects.create(owner=self.user, name="Сохранённый", calculator_type=Estimate.TYPE_SHEET)
        self.client.force_login(self.user)

        response = self.client.get(reverse("calculator_estimate", args=[estimate.pk]))

        self.assertContains(response, "window.location.href='/calculator/?calculator='+this.value")
        self.assertContains(response, "Открыть новый пустой расчёт?")

    def test_autosave_creates_then_updates_a_single_estimate(self):
        self.client.force_login(self.user)
        row = {"category": "paper", "item_id": self.item.pk, "quantity": 25, "custom": False,
               "creation_key": str(uuid4())}
        payload = {"name": "Автосохранение", "product_quantity": 100, "work_hours": "1.0",
                   "request_key": str(uuid4()), "lines_json": json.dumps([row])}
        created = self.client.post(reverse("calculator_estimate_create"), payload)
        self.assertEqual(created.status_code, 200)
        saved = created.json()
        pk, line_id = saved["pk"], saved["lines"][0]["id"]
        retry = self.client.post(reverse("calculator_estimate_create"), payload).json()
        self.assertEqual((retry["pk"], retry["lines"][0]["id"]), (pk, line_id))
        self.assertEqual(Estimate.objects.filter(owner=self.user).count(), 1)
        url = reverse("calculator_estimate_save", args=[pk])
        row["id"], row["quantity"] = line_id, 40
        payload.update(name="Автосохранение 2", product_quantity=200, revision=saved["revision"],
                       lines_json=json.dumps([row]))
        updated = self.client.post(url, payload)
        self.assertEqual(updated.status_code, 200, updated.content)
        saved = updated.json()
        estimate = Estimate.objects.get(pk=pk)
        self.assertEqual(estimate.name, "Автосохранение 2")
        self.assertEqual(estimate.lines.get().pk, line_id)
        self.assertEqual(estimate.lines.get().quantity, Decimal("40"))
        # A stale repeat or an omitted row cannot overwrite the calculation.
        self.assertEqual(self.client.post(url, payload).status_code, 400)
        payload.update(revision=saved["revision"], lines_json="[]")
        self.assertEqual(self.client.post(url, payload).status_code, 400)
        self.assertTrue(estimate.lines.get().is_active)
        # Explicit removal retains the old line and its financial snapshot.
        payload["removed_line_ids"] = json.dumps([line_id])
        removed = self.client.post(url, payload)
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertEqual(removed.json()["lines"], [])
        self.assertEqual(estimate.lines.get().pk, line_id)
        self.assertFalse(estimate.lines.get().is_active)
        self.assertEqual(estimate.lines.get().quantity, Decimal("40"))

    def test_autosave_reports_invalid_input_without_saving(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("calculator_estimate_create"), {
            "name": "Плохие часы", "product_quantity": 1, "work_hours": "0.3", "lines_json": "[]",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())
        self.assertFalse(Estimate.objects.exists())

    def test_duplicate_copies_lines_into_a_new_estimate(self):
        self.client.force_login(self.user)
        self.client.post(reverse("calculator_home"), {
            "name": "Оригинал", "product_quantity": 50, "work_hours": "2.0",
            "lines_json": json.dumps([{"category": "paper", "item_id": self.item.pk, "quantity": 25, "custom": False}]),
        })
        original = Estimate.objects.get()

        response = self.client.post(reverse("calculator_estimate_duplicate", args=[original.pk]))

        self.assertEqual(response.status_code, 302)
        copy = Estimate.objects.exclude(pk=original.pk).get()
        self.assertEqual(copy.name, "Оригинал (копия)")
        self.assertEqual(copy.product_quantity, 50)
        self.assertEqual(copy.lines.count(), original.lines.count())
        self.assertRedirects(response, reverse("calculator_estimate", args=[copy.pk]))

    def test_duplicate_of_another_users_estimate_is_blocked(self):
        other = get_user_model().objects.create_user(username="someone-else", password="password")
        estimate = Estimate.objects.create(owner=other, name="Чужой")
        self.client.force_login(self.user)

        response = self.client.post(reverse("calculator_estimate_duplicate", args=[estimate.pk]))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(Estimate.objects.count(), 1)

    def test_new_calculation_does_not_replace_existing_estimate(self):
        first = Estimate.objects.create(owner=self.user, name="Первый", calculator_type=Estimate.TYPE_SHEET)
        self.client.force_login(self.user)

        response = self.client.post(reverse("calculator_home"), {
            "calculator_type": Estimate.TYPE_SHEET,
            "name": "Второй",
            "comment": "Новая версия",
            "product_quantity": 1,
            "work_hours": "0",
            "lines_json": "[]",
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Estimate.objects.filter(owner=self.user).count(), 2)
        first.refresh_from_db()
        self.assertEqual(first.name, "Первый")

    def test_admin_can_reorder_price_items_inside_category(self):
        admin = get_user_model().objects.create_superuser(username="price-admin", password="password")
        first = PriceItem.objects.create(category="paper", name="Первая", unit_price="1", sort_order=10)
        second = PriceItem.objects.create(category="paper", name="Вторая", unit_price="2", sort_order=20)
        self.client.force_login(admin)

        list_response = self.client.get(reverse("admin:calculator_sheetpriceitem_changelist"))
        self.assertContains(list_response, '<td class="field-drag_handle">', html=False)

        response = self.client.post(
            reverse("admin:calculator_sheetpriceitem_reorder"),
            data=json.dumps({"ids": [second.pk, first.pk]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertLess(second.sort_order, first.sort_order)
