from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from tenders.models import TenderEstimate

from . import services
from .models import FilterSettings, Tender


class RiskTriggerTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin", password="x")
        self.client.force_login(self.admin)
        settings = FilterSettings.load()
        settings.include_words = "кружки"
        settings.save()

    def _reviewed_tender(self, title="Поставка флагов"):
        return Tender.objects.create(
            purchase_number="1", title=title, review=Tender.INTERESTING,
            collecting_finished_at=timezone.now() + timedelta(days=5),
            notification_raw={"source": {}},
        )

    def test_card_read_does_not_start_independent_risk_analysis(self):
        tender = self._reviewed_tender()
        with patch("tender_selection.views.notification_for", return_value={"source": {}}), \
                patch("tender_selection.views.extras_for", return_value=([], [])), \
                patch("tender_selection.services.documents_html") as fetch:
            response = self.client.get(f"/tender-selection/{tender.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-risk-autostart")
        self.assertNotContains(response, "data-risk-refresh")
        fetch.assert_not_called()

    def test_legacy_endpoint_only_reads(self):
        tender = self._reviewed_tender()
        with patch("tender_selection.services.documents_html") as fetch:
            response = self.client.get(f"/tender-selection/{tender.pk}/risk/?refresh=1")
        self.assertEqual(response.status_code, 200)
        fetch.assert_not_called()
        tender.refresh_from_db()
        self.assertIsNone(tender.risk_checked_at)


class NotParticipatedArchiveTests(TestCase):
    def test_not_participated_moves_tender_to_archive(self):
        admin = get_user_model().objects.create_superuser("admin", password="x")
        self.client.force_login(admin)
        tender = Tender.objects.create(purchase_number="1", status=Tender.PUSHED, review=Tender.INTERESTING)
        estimate = TenderEstimate.objects.create(owner=admin, tender=tender, tender_number="1", name="Ручки")

        self.client.post(f"/tenders/pipeline/{estimate.pk}/status/", {"status": Tender.OUTCOME_NOT_PARTICIPATED})
        tender.refresh_from_db()

        self.assertEqual(tender.status, Tender.DISMISSED)
        self.assertIsNotNone(tender.archived_at)
