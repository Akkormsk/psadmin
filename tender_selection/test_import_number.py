import os
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from .models import Tender, TenderHistory
from .services import import_tender_by_number
from .gosplan import GosplanError, GosplanNotFoundError


class ImportByNumberTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('import-owner', password='test')
        self.number = '0123456789012345678'
        self.record = {'purchase_number': self.number, 'object_info': 'Поставка блокнотов', 'max_price': '5000', 'customers': ['1234567890']}
        self.client.force_login(self.user)

    def test_import_and_repeat_preserve_existing_lifecycle(self):
        with patch('tender_selection.gosplan.fetch_purchase', return_value=self.record) as fetch:
            result = import_tender_by_number(self.user, self.number)
            self.assertTrue(result['created'])
            tender = Tender.objects.get(pk=result['tender_id'])
            self.assertEqual(tender.title, 'Поставка блокнотов')
            tender.status = 'hidden'; tender.save(update_fields=['status'])
            repeated = import_tender_by_number(self.user, self.number)
            self.assertFalse(repeated['created'])
            fetch.assert_called_once_with(self.number)
            tender.refresh_from_db(); self.assertEqual(tender.status, 'hidden')

    def test_missing_invalid_and_network_errors_leave_no_empty_card(self):
        for record in (None, {}, {'purchase_number': '0000000000000000000', 'object_info': 'Чужая закупка'}, {'purchase_number': self.number}):
            with patch('tender_selection.gosplan.fetch_purchase', return_value=record), self.assertRaises(ValueError):
                import_tender_by_number(self.user, self.number)
        with patch('tender_selection.gosplan.fetch_purchase', side_effect=GosplanNotFoundError('404')), self.assertRaisesRegex(ValueError, 'не найдена'):
            import_tender_by_number(self.user, self.number)
        with patch('tender_selection.gosplan.fetch_purchase', side_effect=GosplanError('offline')), self.assertRaises(ValueError):
            import_tender_by_number(self.user, self.number)
        with patch('tender_selection.gosplan.fetch_purchase') as fetch, self.assertRaises(ValueError):
            import_tender_by_number(self.user, '123')
        fetch.assert_not_called()
        self.assertFalse(Tender.objects.exists())

    def test_http_json_and_permissions_and_template(self):
        url = reverse('tender_selection:import_by_number')
        with patch('tender_selection.gosplan.fetch_purchase', return_value=self.record):
            response = self.client.post(url, {'purchase_number': self.number}, HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['url'], reverse('tender_selection:detail', args=[response.json()['tender_id']]))
        response = self.client.get(reverse('tender_selection:list') + '?view=list')
        self.assertNotContains(response, 'id="ts-import-form"')
        self.assertNotContains(response, 'id="ts-number-lookup"')
        self.assertContains(response, 'id="ts-search"')
        self.user.is_superuser = False; self.user.save(update_fields=['is_superuser'])
        self.assertEqual(self.client.post(url, {'purchase_number': self.number}).status_code, 403)
        with self.assertRaises(ValueError):
            import_tender_by_number(self.user, self.number)

    def test_single_search_checks_local_stages_and_history_before_external_lookup(self):
        url = reverse("tender_selection:list")
        def search(q, **filters):
            return self.client.get(url, {"view": "list", "q": q, **filters})

        with patch("tender_selection.gosplan.fetch_purchase") as fetch:
            for q in ("Блокноты", "1234567890", self.number[:-1], ""):
                page = search(q)
                self.assertNotContains(page, 'id="ts-number-lookup"')
            page = search(self.number)
            self.assertContains(page, 'id="ts-number-lookup"')
            self.assertContains(page, f'name="purchase_number" value="{self.number}"')
            tender = Tender.objects.create(purchase_number=self.number, title="Поставка блокнотов",
                                           status=Tender.DISMISSED)
            page = search(self.number, source="eat")
            self.assertContains(page, 'class="ts-number-match"')
            self.assertContains(page, "Архив")
            self.assertNotContains(page, 'id="ts-number-lookup"')
            result = import_tender_by_number(self.user, self.number)
            self.assertEqual(result["tender_id"], tender.pk)
            self.assertFalse(result["created"])
            other = "1234567890123456789"
            TenderHistory.objects.create(source=Tender.EIS, law="fz44", purchase_number=other,
                                         title="Сохранённая запись", reason_text="Не прошла отбор")
            page = search(other)
            self.assertContains(page, "Сохранённая запись")
            self.assertContains(page, "Не прошла отбор")
            self.assertNotContains(page, 'id="ts-number-lookup"')
            with self.assertRaisesRegex(ValueError, "истории источников"):
                import_tender_by_number(self.user, other)
            fetch.assert_not_called()

    def test_manual_sync_ui_is_environment_scoped_and_does_not_start_collector(self):
        url = reverse("tender_selection:list") + "?view=list"
        with patch.dict(os.environ, {"PSADMIN_MANUAL_SYNC_UI": "0"}):
            self.assertNotContains(self.client.get(url), "data-manual-sync")
        with patch.dict(os.environ, {"PSADMIN_MANUAL_SYNC_UI": "1"}), patch("tender_selection.views.pull_tenders_now") as pull:
            page = self.client.get(url)
            self.assertContains(page, "data-manual-sync")
            # The shared .ts-menu summary supplies the disclosure chevron.
            import re
            summary = re.search(r'<details class="ts-menu ts-sync-menu"[^>]*>\s*<summary>(.*?)</summary>', page.content.decode(), re.S)
            self.assertIsNotNone(summary)
            self.assertEqual(summary.group(1).count("<svg"), 1)
            self.assertContains(page, "За последние сутки")
            self.assertContains(page, "За последние 3 дня")
            self.assertContains(page, "За последнюю неделю")
            self.assertContains(page, "Ручной запуск по периоду ещё не подключён.")
            self.assertNotContains(page, 'id="ts-pull-form"')
            pull.assert_not_called()

    def test_assistant_requires_confirmation_and_uses_same_executor(self):
        from tenders.assistant_tools import execute_tool, AssistantToolConfirmationRequired
        with self.assertRaises(AssistantToolConfirmationRequired):
            execute_tool('tender.import_by_number', self.user, {'purchase_number': self.number})
        with patch('tender_selection.gosplan.fetch_purchase', return_value=self.record):
            result = execute_tool('tender.import_by_number', self.user, {'purchase_number': self.number}, confirmed=True)
        self.assertTrue(result['created'])
