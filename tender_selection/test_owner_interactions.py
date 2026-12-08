from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from tenders.business_registry import execute_tool
from tenders.models import OwnerFeedbackEvent, OwnerInteraction, TenderSourceItem

from .models import Tender


class OwnerInteractionAnswerTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("interaction-admin", password="x")
        self.client.force_login(self.admin)
        self.tender = Tender.objects.create(purchase_number="v2-question", title="Тестовая позиция")
        self.item = TenderSourceItem.objects.create(
            tender=self.tender, source_key="notification:test", source_type="notification", original_text="Позиция"
        )
        self.interaction = OwnerInteraction.objects.create(
            tender=self.tender, source_item=self.item, question="Укажите тираж.", possible_answers={"options": ["100", "500"]}
        )

    def test_answer_is_persisted_and_resolves_only_this_question(self):
        response = self.client.post(
            reverse("tender_selection:owner_interaction_answer", args=[self.tender.pk, self.interaction.pk]),
            {"answer": "500"},
            secure=True,
        )

        self.assertRedirects(response, f"{reverse('tender_selection:detail', args=[self.tender.pk])}#owner-question-{self.interaction.pk}", fetch_redirect_response=False)
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.status, "resolved")
        event = OwnerFeedbackEvent.objects.get(interaction=self.interaction)
        self.assertEqual(event.raw_text, "500")
        self.assertEqual(event.scope, "current_tender")
        self.assertEqual(event.actor, self.admin)

    def test_ajax_radio_answer_is_idempotent_and_does_not_redirect(self):
        url = reverse("tender_selection:owner_interaction_answer", args=[self.tender.pk, self.interaction.pk])
        for attempt in range(2):
            response = self.client.post(url, {"answer": "500"}, secure=True, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['status'], 'resolved')
            self.assertEqual(response.json()['changed'], attempt == 0)
        self.assertEqual(OwnerFeedbackEvent.objects.filter(interaction=self.interaction).count(), 1)

    def test_blank_answer_keeps_question_open(self):
        response = self.client.post(
            reverse("tender_selection:owner_interaction_answer", args=[self.tender.pk, self.interaction.pk]),
            {"answer": "   "},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.interaction.refresh_from_db()
        self.assertEqual(self.interaction.status, "open")
        self.assertFalse(OwnerFeedbackEvent.objects.exists())

    def test_accepting_document_proposals_replaces_only_their_parent(self):
        other = TenderSourceItem.objects.create(tender=self.tender, source_key="notification:other", source_type="notification", original_text="Другая позиция")
        proposal = TenderSourceItem.objects.create(tender=self.tender, source_key="proposal:1", source_type="document_proposal", original_text="Деталь", parent=self.item, is_active=False)

        response = self.client.post(reverse("tender_selection:document_proposal_action", args=[self.tender.pk, self.item.pk]), {"action": "accept"}, secure=True)

        self.assertEqual(response.status_code, 302)
        self.item.refresh_from_db(); other.refresh_from_db(); proposal.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertTrue(other.is_active)
        self.assertTrue(proposal.is_active)
        self.assertEqual(proposal.source_type, "document_extraction")

    def test_document_proposal_action_uses_the_same_executor_as_the_assistant(self):
        proposal = TenderSourceItem.objects.create(
            tender=self.tender, source_key="proposal:assistant", source_type="document_proposal",
            original_text="Деталь", parent=self.item, is_active=False,
        )

        result = execute_tool("tender.document_proposals", self.admin, {
            "tender_id": self.tender.pk,
            "parent_id": self.item.pk,
            "decision": "accept",
        }, confirmed=True)

        self.assertEqual(result, {"tender_id": self.tender.pk, "decision": "accept", "changed": 1})
        self.item.refresh_from_db()
        proposal.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertTrue(proposal.is_active)
        self.assertEqual(proposal.source_type, "document_extraction")
