from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch

from core.assistant_learning import split_proposal, stage_proposal, confirm_proposal, ORIGIN
from core.assistant_memory import memory_context
from core.models import AssistantMemory, AssistantProfile, ExternalMCPGrant
from tenders.models import OwnerInteraction
from tenders.chat_conversations import _add_message


class AssistantLearningTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("learning-owner", "a@example.com", "pw")
        self.other = get_user_model().objects.create_superuser("learning-other", "b@example.com", "pw")
        self.grant = ExternalMCPGrant.objects.create(owner=self.owner, name="Luna", digest="d"*64, tools=[])
        self.profile = AssistantProfile.objects.create(grant=self.grant, proactivity="off")
        self.conversation = OwnerInteraction.objects.create(question="Learning", status="open",
            engine_key=f"external:{self.grant.pk}", context={"kind": "assistant_conversation",
                "owner_id": self.owner.pk, "integration_id": self.grant.pk, "external_turn": "done"})
        self.rule = "Листовая печать: разные товары — отдельные запуски с отдельной подготовкой."

    def propose(self, reason="explicit"):
        return stage_proposal(self.conversation, self.owner, {"text": self.rule, "reason": reason})

    def confirm(self, event, **kwargs):
        return confirm_proposal(self.conversation, self.owner, event.pk, **kwargs)

    def test_parser_separates_answer_and_draft_and_rejects_invalid(self):
        answer, draft = split_proposal('Итого 2165,95 руб.\nPSADMIN_MEMORY: {"text":"Разные запуски","reason":"explicit"}')
        self.assertEqual(answer, "Итого 2165,95 руб.")
        self.assertEqual(draft["text"], "Разные запуски")
        for bad in ('PSADMIN_MEMORY: invalid', 'PSADMIN_MEMORY: {"text":"x","reason":"unknown"}',
                    'PSADMIN_MEMORY: {"text":"x","reason":"explicit"}\nТекст'):
            self.assertIsNone(split_proposal(bad)[1])

    def test_explicit_off_requires_confirmation_and_is_shared(self):
        event = self.propose()
        self.assertEqual(event.payload["data"]["origin"], ORIGIN)
        self.assertFalse(AssistantMemory.objects.exists())
        edited = self.rule + " Учитывать наладку."
        receipt, replayed = self.confirm(event, accept=True, edited_text=edited)
        self.assertEqual(receipt["status"], "completed")
        self.assertFalse(replayed)
        self.assertEqual(AssistantMemory.objects.get(owner=self.owner).text, edited)
        self.assertIn(edited, memory_context(self.owner.pk))
        self.assertNotIn(edited, memory_context(self.other.pk))
        self.assertTrue(self.confirm(event, accept=True)[1])
        self.assertEqual(AssistantMemory.objects.count(), 1)

    def test_modes_and_rejection(self):
        self.assertIsNone(self.propose("important"))
        self.assertIsNone(self.propose("correction"))
        self.profile.proactivity = "corrections"
        self.profile.save()
        self.assertIsNone(self.propose("important"))
        event = self.propose("correction")
        self.confirm(event, accept=False)
        self.assertFalse(AssistantMemory.objects.exists())
        self.assertIsNone(self.propose("correction"))
        self.assertIsNotNone(self.propose("explicit"))
        self.profile.proactivity = "important"
        self.profile.save()
        self.rule = "Другой устойчивый факт."
        self.assertIsNotNone(self.propose("important"))

    def test_stale_and_wrong_owner(self):
        event = self.propose()
        with self.assertRaises(ValueError):
            confirm_proposal(self.conversation, self.other, event.pk, accept=True)
        _add_message(self.conversation, self.owner, "user", "Измени правило")
        with self.assertRaises(ValueError):
            self.confirm(event, accept=True)
        self.assertFalse(AssistantMemory.objects.exists())

    @patch("tenders.chat_ui.ensure_engine_allowed")
    def test_http_confirmation_uses_owner_session(self, allowed):
        event = self.propose()
        url = reverse("assistant_conversation_action_confirm", args=[self.conversation.pk, event.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {"accept": "yes"}, secure=True).status_code, 404)
        self.client.force_login(self.owner)
        response = self.client.post(url, {"accept": "yes"}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AssistantMemory.objects.get().text, self.rule)
