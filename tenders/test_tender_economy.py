import json
from decimal import Decimal
from copy import deepcopy
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from tender_selection.models import Tender
from .models import TenderSettings, TenderEstimate
from .product_editing import product_editor, save_products
from .calculation_v2_pipeline import ingest_source_items, build_commercial_items
from .test_calculation_v2_pipeline import notification, raw_item


class TenderEconomyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("economy", password="test")
        self.client.force_login(self.user)
        TenderSettings.objects.create(default_reduction_percent=Decimal("30"), vat_rate=Decimal("5"))
        self.tender = Tender.objects.create(purchase_number="economy-test", title="Сумка", max_price=10000,
            notification_raw=notification([raw_item("Сумка", "100")], []))
        ingest_source_items(self.tender)
        build_commercial_items(tender=self.tender)
        state = product_editor(self.tender)
        state["items"][0].update(nmck="100", mode="manual", cost_entry="parts", material="45", application="0", logistics="0")
        save_products(self.user, self.tender.pk, state)
        self.estimate = self.tender.estimates.get()
        self.detail_url = reverse("tender_selection:detail", args=[self.tender.pk])
        self.save_url = reverse("tender_selection:save_tender_economy", args=[self.tender.pk])

    def snapshot(self, **params):
        return self.client.get(self.detail_url, {"analysis_snapshot":"1", **params}, secure=True)

    def test_preview_and_save_share_calculator_without_touching_product_lines(self):
        from .estimate_actions import economy_revision
        lines = list(self.estimate.lines.values())
        original = deepcopy(self.estimate.summary_snapshot)
        preview_url = reverse("tender_selection:preview_tender_economy", args=[self.tender.pk])
        compact = self.client.get(preview_url, {"reduction_percent":"20", "russia_delivery":"500"},
                                  secure=True)
        self.assertEqual(compact.status_code, 200)
        self.assertEqual(Decimal(compact.json()["summary"]["net_profit"]), Decimal("2600"))
        self.assertEqual(Decimal(compact.json()["economy"]["profit"]), Decimal("2600"))
        self.assertEqual(compact.json()["lines"][0]["finance_key"], f"source-{self.estimate.lines.get().requirements['source_item_id']}")
        self.assertIn("Чистая прибыль", compact.json()["economy"]["results_html"])
        self.assertNotIn("card", compact.json())
        preview = self.snapshot(economy_preview="1", reduction="20", delivery="500")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.context["tender_economy"]["profit"], Decimal("2600"))
        self.assertEqual(preview.context["product_finance_totals"]["rrp_total"], Decimal("8000"))
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot, original)
        self.assertEqual(self.estimate.reduction_percent, Decimal("30"))
        revision = economy_revision(self.estimate)
        result = self.client.post(self.save_url, {"reduction_percent":"20", "russia_delivery":"500",
            "revision":revision}, content_type="application/json", secure=True)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertIn("summary", result.json())
        self.assertEqual(Decimal(result.json()["summary"]["net_profit"]), Decimal("2600"))
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot["net_profit"], "2600.00")
        self.assertEqual(list(self.estimate.lines.values()), lines)
        self.assertEqual(self.tender.estimates.count(), 1)
        self.assertEqual(self.snapshot().context["tender_economy"]["profit"], Decimal("2600"))
        conflict = self.client.post(self.save_url, {"reduction_percent":"21", "russia_delivery":"0",
            "revision":revision}, content_type="application/json", secure=True)
        self.assertEqual(conflict.status_code, 400)

    def test_strategy_preview_and_price_limits_use_current_economy(self):
        response = self.snapshot(full_card="1")
        strategy = response.context["strategy"]
        self.assertTrue(strategy["complete"])
        self.assertContains(response, "Стратегия участия")
        self.assertContains(response, 'type="range" data-strategy-slider')
        self.assertContains(response, "Сохранить как план")
        self.assertContains(response, 'class="ts-strategy-track"')
        self.assertNotContains(response, "Рынок · центральные 50%")
        self.assertEqual(strategy["plan"]["profit"], response.context["tender_economy"]["profit"])
        self.assertGreaterEqual(strategy["target"]["roi"], strategy["good"])
        self.assertGreaterEqual(strategy["floor"]["roi"], strategy["thin"])
        original = deepcopy(self.estimate.summary_snapshot)
        preview = self.snapshot(economy_preview="1", strategy_preview="1", reduction="20", delivery="500")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(Decimal(preview.json()["economy"]["profit"]), Decimal("2600"))
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot, original)
        self.assertEqual(self.estimate.reduction_percent, Decimal("30"))
        line = self.estimate.lines.get()
        requirements = deepcopy(line.requirements)
        requirements["card_edit"]["known"] = False
        line.requirements = requirements
        line.save(update_fields=["requirements"])
        result = self.snapshot(full_card="1")
        self.assertFalse(result.context["strategy"]["complete"])
        self.assertNotContains(result, 'type="range" data-strategy-slider')
        self.assertEqual(result.context["strategy"]["cost_progress"], {"total": 1, "confirmed": 0})
        locked = self.snapshot(strategy_only="1")
        self.assertContains(locked, 'data-strategy-locked', count=1)
        self.assertContains(locked, 'aria-hidden="true" inert')
        self.assertContains(locked, 'data-strategy-products-link', count=1)
        self.assertContains(locked, 'value="0" max="1"')
        self.assertContains(locked, 'aria-label="Настройки аналитики (новая вкладка)"', count=1)
        self.assertNotContains(locked, 'К экономике')
        self.assertNotContains(locked, 'data-strategy-preview')
        self.assertNotContains(locked, 'type="range"')
        requirements["card_edit"]["known"] = True
        line.requirements = requirements
        line.save(update_fields=["requirements"])
        ready = self.snapshot(strategy_only="1")
        self.assertNotContains(ready, 'data-strategy-locked')
        self.assertNotContains(ready, 'data-strategy-products-link')
        self.assertContains(ready, 'type="range" data-strategy-slider')
        self.assertContains(ready, 'Сохранить как план')

    def test_changed_conditions_warn_without_blocking_working_economy(self):
        from .input_freshness import estimate_input_status
        self.estimate.summary_snapshot["conditions_fingerprint"] = "old-conditions"
        self.estimate.save(update_fields=["summary_snapshot"])
        status = estimate_input_status(self.estimate)
        self.assertEqual(status["state"], "stale")
        self.assertEqual(status["financial_state"], "current")
        result = self.snapshot(full_card="1")
        self.assertNotContains(result, "Цены сохранены; изменения требований")
        self.assertNotContains(result, "Проверка товаров")
        self.assertContains(result, 'type="range" data-strategy-slider')
        self.assertTrue(result.context["strategy"]["complete"])
        self.assertEqual(self.estimate.display_status(), "Готово")
        self.assertIsNotNone(result.context["navigation_result"].get("roi"))
        self.assertEqual(result.context["product_finance_totals"]["profit"], Decimal("2500"))
        self.assertEqual(result.context["tender_economy"]["profit"], Decimal("2150"))
        preview = self.client.get(reverse("tender_selection:preview_tender_economy", args=[self.tender.pk]),
                                  {"reduction_percent": "20", "russia_delivery": "500"}, secure=True)
        self.assertEqual(Decimal(preview.json()["economy"]["profit"]), Decimal("2600"))
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot["conditions_fingerprint"], "old-conditions")

    def test_strategy_preview_uses_small_shared_response_and_save_returns_finances(self):
        from .estimate_actions import economy_revision
        from unittest.mock import patch
        original = deepcopy(self.estimate.summary_snapshot)
        url = reverse("tender_selection:preview_tender_economy", args=[self.tender.pk])
        params = {"reduction_percent": "20", "russia_delivery": "500",
                  "scenario_only": "1", "revision": economy_revision(self.estimate)}
        with patch("tenders.product_financials.compact_financial_preview", side_effect=AssertionError("HTML preview")):
            result = self.client.get(url, params, secure=True)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(set(result.json()), {"economy"})
        self.assertEqual(Decimal(result.json()["economy"]["profit"]), Decimal("2600"))
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot, original)
        response = self.client.post(self.save_url, data=json.dumps({
            "reduction_percent": "20", "russia_delivery": "500",
            "revision": economy_revision(self.estimate), "include_display": True,
        }), content_type="application/json", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.json()["economy"]["profit"]), Decimal("2600"))
        self.assertEqual(Decimal(response.json()["total"]["rrp_total"]), Decimal("8000"))
        self.assertFalse(response.json()["full_refresh_required"])

    def test_missing_old_conditions_version_is_not_a_financial_block(self):
        self.estimate.summary_snapshot.pop("conditions_fingerprint", None)
        self.estimate.save(update_fields=["summary_snapshot"])
        result = self.snapshot(full_card="1")
        self.assertTrue(result.context["strategy"]["complete"])
        self.assertContains(result, 'type="range" data-strategy-slider')

    def test_changed_batch_quantity_still_blocks_working_economy(self):
        from .input_freshness import estimate_input_status
        line = self.estimate.lines.get()
        good = line.commercial_item
        good.quantity += 1
        good.save(update_fields=["quantity"])
        status = estimate_input_status(self.estimate)
        self.assertEqual(status["financial_state"], "stale")
        result = self.snapshot(full_card="1")
        self.assertFalse(result.context["strategy"]["complete"])
        self.assertNotContains(result, 'type="range" data-strategy-slider')

    def test_market_strategy_maps_official_price_to_working_base(self):
        from tender_selection.participation_strategy import strategy_for
        settings = TenderSettings.objects.first()
        economy = {"complete": True, "nmck": Decimal("10000"), "base": Decimal("12000"),
                   "purchase": Decimal("4500"), "delivery": Decimal("500"),
                   "vat_rate": Decimal("5"), "reduction": Decimal("30"), "editable": True}
        stats = {"median": 30, "charts": {"q1_value": 20, "q3_value": 40, "discounts": [20, 30, 40]}}
        strategy = strategy_for(economy, stats, settings)
        self.assertTrue(strategy["corrected"])
        self.assertEqual(strategy["market_row"]["price"], Decimal("7000"))
        self.assertEqual(strategy["market_row"]["discount"], Decimal("41.67"))
        self.assertEqual(strategy["lower"], Decimal("16.67"))
        self.assertEqual(strategy["coverage"]["total"], 3)

    def test_compact_preview_does_not_show_profit_for_incomplete_cost(self):
        line = self.estimate.lines.get()
        requirements = deepcopy(line.requirements)
        requirements["card_edit"]["known"] = False
        line.requirements = requirements
        line.save(update_fields=["requirements"])
        preview_url = reverse("tender_selection:preview_tender_economy", args=[self.tender.pk])
        response = self.client.get(preview_url, {"reduction_percent":"20", "russia_delivery":"0"},
                               secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["economy"]["profit"])
        self.assertIn("пока неизвестны", response.json()["economy"]["results_html"])

    def test_completed_tender_economy_remains_hypothetical(self):
        from .estimate_actions import economy_revision
        line = self.estimate.lines.get()
        requirements = deepcopy(line.requirements)
        requirements["card_edit"]["known"] = False
        line.requirements = requirements
        line.save(update_fields=["requirements"])
        result = self.snapshot()
        self.assertIsNone(result.context["tender_economy"]["profit"])
        self.assertIsNone(result.context["tender_economy"]["expenses"])
        self.assertEqual(result.context["tender_economy"]["offer"], Decimal("7000"))
        requirements["card_edit"]["known"] = True
        line.requirements = requirements
        line.save(update_fields=["requirements"])
        self.tender.contract_price = Decimal("6234.56")
        self.tender.contract_reduction_percent = Decimal("37.65")
        self.tender.bid_price = Decimal("6400")
        self.estimate.status = TenderEstimate.Status.FINALIZED
        self.estimate.save(update_fields=["status", "updated_at"])
        for outcome in (Tender.OUTCOME_PUBLISHED, Tender.OUTCOME_LOST, Tender.OUTCOME_WON):
            self.tender.outcome_status = outcome
            self.tender.save(update_fields=["outcome_status", "contract_price",
                                            "contract_reduction_percent", "bid_price"])
            self.estimate.refresh_from_db()
            before = self.estimate.reduction_percent
            result = self.snapshot(economy_preview="1", reduction="20", delivery="500")
            self.assertEqual(result.status_code, 200)
            self.assertTrue(result.context["tender_economy"]["editable"])
            expected_offer = Decimal("6234.56") if outcome == Tender.OUTCOME_WON else Decimal("8000")
            expected_profit = Decimal("922.83") if outcome == Tender.OUTCOME_WON else Decimal("2600")
            self.assertEqual(result.context["product_finance_totals"]["rrp_total"], expected_offer)
            self.assertEqual(result.context["tender_economy"]["profit"], expected_profit)
            self.estimate.refresh_from_db()
            self.assertEqual(self.estimate.reduction_percent, before)
            result = self.client.post(self.save_url, {"reduction_percent":"20", "russia_delivery":"500",
                "revision":economy_revision(self.estimate)}, content_type="application/json", secure=True)
            self.assertEqual(result.status_code, 200, result.content)
            self.tender.refresh_from_db()
            self.assertEqual(self.tender.outcome_status, outcome)
            self.assertEqual(self.tender.contract_price, Decimal("6234.56"))
            self.assertEqual(self.tender.contract_reduction_percent, Decimal("37.65"))
            self.assertEqual(self.tender.bid_price, Decimal("6400"))
            self.estimate.refresh_from_db()
            self.assertEqual(self.estimate.status, TenderEstimate.Status.FINALIZED)
            self.assertEqual(self.snapshot().context["tender_economy"]["profit"], expected_profit)

    def test_result_lifecycle_keeps_plan_and_confirms_fact_in_history(self):
        from tender_selection.models import TenderHistory
        from tender_selection.results import save_result_comment, complete_tender_result
        from .estimate_actions import set_tender_estimate_status, save_tender_economy
        set_tender_estimate_status(self.user, self.estimate.pk, Tender.OUTCOME_PENDING)
        history = TenderHistory.objects.get(tender=self.tender)
        plan = deepcopy(history.participation_snapshot)
        self.assertTrue(plan["complete"])
        self.assertEqual(Decimal(plan["offer"]), Decimal("7000"))
        self.tender.refresh_from_db()
        self.tender.outcome_status = Tender.OUTCOME_WON
        self.tender.contract_price = Decimal("8000")
        self.tender.contract_reduction_percent = Decimal("20")
        self.tender.save(update_fields=["outcome_status", "contract_price", "contract_reduction_percent"])
        save_tender_economy(self.user, self.tender.pk, "99", "500")
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.reduction_percent, Decimal("30"))
        response = self.snapshot(full_card="1")
        self.assertContains(response, "Экономика контракта")
        self.assertEqual(response.context["tender_economy"]["offer"], Decimal("8000"))
        self.assertEqual(response.context["tender_economy"]["profit"], Decimal("2600"))
        save_result_comment(self.user, self.tender.pk, "Новая цена доставки")
        close_url = reverse("tender_selection:complete_tender_result", args=[self.tender.pk])
        self.client.post(close_url, {}, secure=True)
        history.refresh_from_db()
        self.assertFalse(history.completion_snapshot)
        complete_tender_result(self.user, self.tender.pk)
        history.refresh_from_db()
        self.tender.refresh_from_db()
        self.assertEqual(history.participation_snapshot, plan)
        self.assertEqual(Decimal(history.completion_snapshot["profit"]), Decimal("2600"))
        self.assertEqual(history.result_comment, "Новая цена доставки")
        self.assertEqual(self.tender.status, Tender.DISMISSED)
        final = deepcopy(history.completion_snapshot)
        complete_tender_result(self.user, self.tender.pk)
        history.refresh_from_db()
        self.assertEqual(history.completion_snapshot, final)

    def test_assistant_uses_same_save_and_invalid_values_rejected(self):
        from .business_registry import execute_tool
        from .estimate_actions import economy_revision
        result = self.client.post(self.save_url, {"reduction_percent":"NaN", "russia_delivery":"0",
            "revision":economy_revision(self.estimate)}, content_type="application/json", secure=True)
        self.assertEqual(result.status_code, 400)
        execute_tool("tender.economy_save", self.user, {"tender_id":self.tender.pk, "reduction_percent":10,
            "russia_delivery":100}, confirmed=True)
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.reduction_percent, Decimal("10"))
        self.assertEqual(self.estimate.russia_delivery, Decimal("100"))

    def test_economy_slider_visible_with_partial_cost_even_when_finalized(self):
        line = self.estimate.lines.get()
        requirements = deepcopy(line.requirements)
        requirements["card_edit"]["known"] = False
        line.requirements = requirements
        line.save(update_fields=["requirements"])
        response = self.snapshot()
        self.assertContains(response, 'data-economy-slider')
        self.assertIsNone(response.context["tender_economy"]["roi"])
        self.assertTrue(response.context["tender_economy"]["editable"])
        self.estimate.status = TenderEstimate.Status.FINALIZED
        self.estimate.save(update_fields=["status", "updated_at"])
        response = self.snapshot()
        self.assertContains(response, 'data-economy-slider')
        self.assertNotContains(response, 'disabled aria-describedby="ts-economy-locked"')
        self.assertTrue(response.context["tender_economy"]["editable"])

    def test_corrected_nmck_warning_tracks_preview_without_changing_official_price(self):
        from .tender_economy import tender_economy
        from django.template.loader import render_to_string
        totals = {"nmck_total": Decimal("20000"), "rrp_total": Decimal("14000")}
        args = (self.user, self.tender, self.estimate, totals, Decimal("10000"))
        economy = tender_economy(*args, Decimal("30"), Decimal("0"), Decimal("5"))
        html = render_to_string("tender_selection/_tender_economy.html",
                                {"tender": self.tender, "tender_economy": economy})
        self.assertIn("НМЦК скорректирована", html)
        self.assertIn("Официальная НМЦК:", html)
        self.assertNotIn("Расчётная база", html)
        self.assertIn("Цена предложения превышает официальную НМЦК", html)
        totals["rrp_total"] = Decimal("9000")
        economy = tender_economy(*args, Decimal("55"), Decimal("0"), Decimal("5"))
        html = render_to_string("tender_selection/_tender_economy.html",
                                {"tender": self.tender, "tender_economy": economy})
        self.assertNotIn("Цена предложения превышает официальную НМЦК", html)
        self.assertEqual(economy["nmck"], Decimal("10000"))
        self.assertEqual(economy["base"], Decimal("20000"))
