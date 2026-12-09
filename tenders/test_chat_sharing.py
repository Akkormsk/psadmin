from urllib.parse import urlsplit
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from cash.models import CashTransaction
from tender_selection.models import Tender
from .chat_conversations import add_assistant_message, create_conversation, upload_attachment
from legacy_agent.conversations import add_debug_event
from .models import KnowledgeRecord, OwnerFeedbackEvent, OwnerInteraction, TenderEstimate


class AssistantSharingTests(TestCase):
    def setUp(self):
        # This fixture covers Legacy deletion, regardless of the server's selected engine.
        mode = patch.dict('os.environ', {'PSADMIN_AGENT_MODE': 'legacy'}, clear=True)
        mode.start()
        self.addCleanup(mode.stop)
        self.user = get_user_model().objects.create_superuser("share-owner", password="password")
        self.other = get_user_model().objects.create_superuser("share-other", password="password")
        self.conversation = create_conversation(self.user)
        add_assistant_message(self.conversation, "Пример ответа", "tool_result", {})
        add_debug_event(self.conversation, "example.stage", event_output={"ok": True})
        self.client.force_login(self.user)

    def link(self, conversation=None):
        response = self.client.post(reverse("assistant_conversation_link", args=[(conversation or self.conversation).pk]))
        self.assertEqual(response.status_code, 200)
        return response.json()["url"]

    def test_link_reads_existing_conversation_and_journal_without_login_or_copy(self):
        before = (OwnerInteraction.objects.count(), OwnerFeedbackEvent.objects.count())
        url = self.link()
        response = Client().get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["conversation"]["id"], self.conversation.pk)
        self.assertEqual(response.json()["messages"][0]["text"], "Пример ответа")
        self.assertEqual(response.json()["debug_journal"][0]["stage"], "example.stage")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual((OwnerInteraction.objects.count(), OwnerFeedbackEvent.objects.count()), before)
        add_assistant_message(self.conversation, "Новый ответ")
        self.assertEqual(len(Client().get(url).json()["messages"]), 2)

    def test_link_generation_requires_owner_and_post(self):
        endpoint = reverse("assistant_conversation_link", args=[self.conversation.pk])
        self.assertEqual(Client().post(endpoint).status_code, 302)
        self.assertEqual(self.client.get(endpoint).status_code, 405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(endpoint).status_code, 404)

    def test_unsigned_tampered_and_other_conversation_links_fail(self):
        url = self.link()
        endpoint = reverse("assistant_conversation_export", args=[self.conversation.pk])
        self.assertEqual(Client().get(endpoint).status_code, 404)
        self.assertEqual(Client().get(url + "x").status_code, 404)
        other = create_conversation(self.other)
        wrong = reverse("assistant_conversation_export", args=[other.pk]) + "?" + urlsplit(url).query
        self.assertEqual(Client().get(wrong).status_code, 404)
        self.assertEqual(Client().post(url).status_code, 405)

    def test_new_conversation_link_points_to_new_conversation(self):
        first = self.link()
        second = create_conversation(self.user)
        second_url = self.link(second)
        self.assertNotEqual(first, second_url)
        self.assertEqual(Client().get(second_url).json()["conversation"]["id"], second.pk)
        self.assertEqual(Client().get(first).json()["conversation"]["id"], self.conversation.pk)

    def test_clear_deletes_open_and_archived_history_but_preserves_business_data(self):
        archived = create_conversation(self.user)
        archived.status = "archived"
        archived.save(update_fields=["status"])
        add_assistant_message(archived, "Архивный ответ")
        upload_attachment(self.conversation, self.user, SimpleUploadedFile("sample.txt", b"example"))
        feedback = self.conversation.feedback_events.first()
        knowledge = KnowledgeRecord.objects.create(feedback_event=feedback, scope_type="test", payload={"fact": "keep"})
        tender = Tender.objects.create(purchase_number="SHARE-001", title="Не удалять")
        estimate = TenderEstimate.objects.create(owner=self.user, tender=tender, tender_number="SHARE-001", name="Не удалять")
        transaction = CashTransaction.objects.create(operation_date="2026-10-25", account="cash", direction="expense", amount=1, reason="Не удалять", created_by=self.user)
        unrelated = OwnerInteraction.objects.create(question="Вопрос по бизнес-объекту", context={"owner_id": self.user.pk})
        url = self.link()
        ids = [self.conversation.pk, archived.pk]
        response = self.client.post(reverse("assistant_conversations_clear"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted"], 2)
        self.assertFalse(OwnerInteraction.objects.filter(pk__in=ids).exists())
        self.assertFalse(OwnerFeedbackEvent.objects.filter(interaction_id__in=ids).exists())
        from .models import ConversationAttachment
        self.assertFalse(ConversationAttachment.objects.filter(conversation_id__in=ids).exists())
        knowledge.refresh_from_db()
        self.assertIsNone(knowledge.feedback_event_id)
        self.assertEqual(knowledge.payload, {"fact": "keep"})
        self.assertTrue(Tender.objects.filter(pk=tender.pk).exists())
        self.assertTrue(TenderEstimate.objects.filter(pk=estimate.pk).exists())
        self.assertTrue(CashTransaction.objects.filter(pk=transaction.pk).exists())
        self.assertTrue(OwnerInteraction.objects.filter(pk=unrelated.pk).exists())
        self.assertEqual(Client().get(url).status_code, 404)

    def test_clear_in_hermes_mode_archives_native_sessions_and_deletes_legacy(self):
        from .models import ChatEngineControl, ConversationAttachment
        with patch.dict('os.environ', {'PSADMIN_MANUAL_SYNC_UI': '1', 'PSADMIN_AGENT_MODE': 'hermes'}, clear=True):
            native = create_conversation(self.user)
            self.assertEqual(native.engine_key, 'hermes')
            native.context['hermes_response_id'] = 'native-session-cursor'
            native.save(update_fields=['context'])
            attachment = upload_attachment(native, self.user, SimpleUploadedFile('native.txt', b'example'))
            add_assistant_message(native, 'Native history')
            already_archived = create_conversation(self.user)
            already_archived.status = 'archived'
            already_archived.save(update_fields=['status'])
            other_native = create_conversation(self.other)
            self.assertEqual(self.conversation.engine_key, 'legacy')
            response = self.client.post(reverse('assistant_conversations_clear'))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['deleted'], 2)
            native.refresh_from_db()
            self.assertEqual(native.status, 'archived')
            self.assertEqual(native.context['hermes_response_id'], 'native-session-cursor')
            self.assertTrue(native.feedback_events.exists())
            self.assertTrue(ConversationAttachment.objects.filter(pk=attachment.pk).exists())
            self.assertFalse(OwnerInteraction.objects.filter(pk=self.conversation.pk).exists())
            self.assertTrue(OwnerInteraction.objects.filter(pk=already_archived.pk, status='archived').exists())
            self.assertTrue(OwnerInteraction.objects.filter(pk=other_native.pk, status='open').exists())
            self.assertFalse(ChatEngineControl.objects.get(pk=1).busy_token)
            self.assertEqual(self.client.post(reverse('assistant_conversations_clear')).json()['deleted'], 0)

    def test_clear_rejects_unresolved_native_turn_without_deleting_either_engine(self):
        with patch.dict('os.environ', {'PSADMIN_MANUAL_SYNC_UI': '1', 'PSADMIN_AGENT_MODE': 'hermes'}, clear=True):
            native = create_conversation(self.user)
            for state in ('running', 'unknown'):
                native.context['hermes_turn'] = {'state': state}
                native.save(update_fields=['context'])
                self.assertEqual(self.client.post(reverse('assistant_conversations_clear')).status_code, 409)
                self.assertTrue(OwnerInteraction.objects.filter(pk=native.pk, status='open').exists())
                self.assertTrue(OwnerInteraction.objects.filter(pk=self.conversation.pk, status='open').exists())

    def test_clear_does_not_touch_other_owner_or_their_link(self):
        other_conversation = create_conversation(self.other)
        self.client.force_login(self.other)
        url = self.link(other_conversation)
        self.client.force_login(self.user)
        self.client.post(reverse("assistant_conversations_clear"))
        self.assertTrue(OwnerInteraction.objects.filter(pk=other_conversation.pk).exists())
        self.assertEqual(Client().get(url).status_code, 200)

    def test_clear_requires_login_post_and_csrf(self):
        endpoint = reverse("assistant_conversations_clear")
        self.assertEqual(Client().post(endpoint).status_code, 302)
        self.assertEqual(self.client.get(endpoint).status_code, 400)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(endpoint).status_code, 403)
        self.assertTrue(OwnerInteraction.objects.filter(pk=self.conversation.pk).exists())
