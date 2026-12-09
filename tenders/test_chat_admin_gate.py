from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch
from .chat_conversations import create_conversation


class AssistantAdminGateTests(TestCase):
    def test_manager_cannot_use_assistant_even_with_own_old_conversation(self):
        manager = get_user_model().objects.create_user("manager", password="test", is_staff=True)
        owner = get_user_model().objects.create_superuser("owner", password="test")
        saved = create_conversation(manager)
        self.client.force_login(manager)
        for name, args, method in (
            ("assistant_console", [], "get"),
            ("assistant_conversations", [], "get"),
            ("assistant_conversations_clear", [], "post"),
            ("assistant_conversation_new", [], "post"),
            ("assistant_conversation_detail", [saved.pk], "get"),
            ("assistant_conversation_debug", [saved.pk], "get"),
            ("assistant_conversation_link", [saved.pk], "post"),
            ("assistant_conversation_export", [saved.pk], "get"),
            ("assistant_conversation_message", [saved.pk], "post"),
            ("assistant_conversation_attachment", [saved.pk], "post"),
            ("assistant_conversation_action_confirm", [saved.pk, 1], "post"),
        ):
            with self.subTest(name=name), patch("tenders.chat_ui.respond") as respond:
                self.assertEqual(getattr(self.client, method)(reverse(name, args=args)).status_code, 403)
                respond.assert_not_called()
        self.assertNotContains(self.client.get(reverse("index")), 'id="assistant-launcher"')
        self.client.force_login(owner)
        self.assertContains(self.client.get(reverse("index")), 'id="assistant-launcher"')
        page = self.client.get(reverse("index"))
        self.assertContains(page, 'id="assistant-mode-select"')
        self.assertContains(page, 'id="assistant-settings-open"')
        self.assertContains(page, 'id="assistant-settings"')
        self.assertContains(page, 'id="assistant-debug-toggle"')
        self.assertContains(page, 'id="assistant-more-menu"')
        self.assertContains(page, 'id="assistant-settings-done"')
        self.assertContains(page, 'id="assistant-settings-back"')
        self.assertContains(page, 'assistant-debug-info')
        self.assertNotContains(page, 'class="assistant-mode__options"')
        self.assertNotContains(page, 'id="assistant-mode-description"')
        self.assertEqual(self.client.get(reverse("assistant_conversations")).status_code, 200)
        self.assertEqual(self.client.post(reverse("assistant_conversation_new")).status_code, 201)
