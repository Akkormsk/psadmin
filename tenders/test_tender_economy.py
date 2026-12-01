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
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot["net_profit"], "2600.00")
        self.assertEqual(list(self.estimate.lines.values()), lines)
        self.assertEqual(self.tender.estimates.count(), 1)
        self.assertEqual(self.snapshot().context["tender_economy"]["profit"], Decimal("2600"))
        conflict = self.client.post(self.save_url, {"reduction_percent":"21", "russia_delivery":"0",
            "revision":revision}, content_type="application/json", secure=True)
        self.assertEqual(conflict.status_code, 400)

    def test_partial_actual_price_and_finalized_protection(self):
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
        self.tender.outcome_status = Tender.OUTCOME_WON
        self.tender.contract_price = Decimal("6234.56")
        self.tender.save(update_fields=["outcome_status", "contract_price"])
        result = self.snapshot()
        self.assertEqual(result.context["tender_economy"]["offer"], Decimal("6234.56"))
        self.assertEqual(result.context["product_finance_totals"]["rrp_total"], Decimal("6234.56"))
        self.assertEqual(result.context["tender_economy"]["profit"], Decimal("1422.83"))
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.reduction_percent, Decimal("30"))
        result = self.client.post(self.save_url, {"reduction_percent":"20", "russia_delivery":"500",
            "revision":economy_revision(self.estimate)}, content_type="application/json", secure=True)
        self.assertEqual(result.status_code, 400)
        self.estimate.status = TenderEstimate.Status.FINALIZED
        self.estimate.save(update_fields=["status", "updated_at"])
        result = self.client.post(self.save_url, {"reduction_percent":"30", "russia_delivery":"500",
            "revision":economy_revision(self.estimate)}, content_type="application/json", secure=True)
        self.assertEqual(result.status_code, 400)

    def test_assistant_uses_same_save_and_invalid_values_rejected(self):
        from .assistant_tools import execute_tool
        from .estimate_actions import economy_revision
        result = self.client.post(self.save_url, {"reduction_percent":"NaN", "russia_delivery":"0",
            "revision":economy_revision(self.estimate)}, content_type="application/json", secure=True)
        self.assertEqual(result.status_code, 400)
        execute_tool("tender.economy_save", self.user, {"tender_id":self.tender.pk, "reduction_percent":10,
            "russia_delivery":100}, confirmed=True)
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.reduction_percent, Decimal("10"))
        self.assertEqual(self.estimate.russia_delivery, Decimal("100"))
