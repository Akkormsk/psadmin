"""Offline regression for the opt-in OpenClaw READ pilot."""
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .chat_errors import ChatEngineError
from .chat_conversations import create_conversation, respond
from .openclaw_chat import configuration


class OpenClawChatTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("claw-owner", "claw@example.test", "fixture")
        self.client.force_login(self.owner)
        self.env = {
            "PSADMIN_MANUAL_SYNC_UI": "1",
            "PSADMIN_LOCAL_HERMES_RETIRED": "1",
            "PSADMIN_EXTERNAL_MCP_ENABLED": "1",
            "PSADMIN_OPENCLAW_ENABLED": "1",
            "PSADMIN_OPENCLAW_API_URL": "http://127.0.0.1:18789/v1/chat/completions",
            "PSADMIN_OPENCLAW_API_TOKEN": "x" * 48,
            "PSADMIN_OPENCLAW_OWNER_ID": str(self.owner.pk),
        }

    def test_default_closed_and_no_public_gateway(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(configuration())
        with patch.dict("os.environ", {**self.env, "PSADMIN_OPENCLAW_API_URL": "http://example.test/v1/chat/completions"}, clear=True):
            self.assertIsNone(configuration())

    def test_selection_and_native_session_isolation(self):
        config = (self.env["PSADMIN_OPENCLAW_API_URL"], "x" * 48, self.owner.pk)
        with patch.dict("os.environ", self.env, clear=True), patch("tenders.openclaw_chat.configuration", return_value=config):
            url = reverse("assistant_conversation_new")
            first = self.client.post(url, {"mode": "openclaw"})
            self.assertEqual(first.status_code, 201)
            self.assertEqual(first.json()["conversation"]["engine"], "openclaw")
            chat = create_conversation(self.owner)
            other = create_conversation(self.owner)
            with patch("tenders.openclaw_chat.request_completion", return_value=("Ответ", {"duration_ms": 1})) as call:
                respond(chat, self.owner, "Первый")
                respond(chat, self.owner, "Второй")
                respond(other, self.owner, "Третий")
                sessions = [args.args[1] for args in call.call_args_list]
                self.assertEqual(sessions[0], sessions[1])
                self.assertNotEqual(sessions[0], sessions[2])
            with patch("tenders.openclaw_chat.request_completion", side_effect=ChatEngineError("unknown")) as call:
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.owner, "Сбой")
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.owner, "Не повторять")
                self.assertEqual(call.call_count, 1)
            switched = self.client.post(url, {"mode": "legacy"})
            self.assertEqual(switched.json()["conversation"]["engine"], "legacy")
            with self.assertRaises(ChatEngineError):
                respond(other, self.owner, "Не переключать")

    def test_second_admin_cannot_enable_pilot(self):
        other = get_user_model().objects.create_superuser("claw-other", "other@example.test", "fixture")
        config = (self.env["PSADMIN_OPENCLAW_API_URL"], "x" * 48, self.owner.pk)
        self.client.force_login(other)
        with patch.dict("os.environ", self.env, clear=True), patch("tenders.openclaw_chat.configuration", return_value=config):
            self.assertEqual(self.client.post(reverse("assistant_conversation_new"), {"mode": "openclaw"}).status_code, 409)

    def test_rename_title_preserves_context_and_owner_boundary(self):
        with patch.dict("os.environ", {}, clear=True):
            chat = create_conversation(self.owner, "До", {"label": "Тендеры"})
            before = dict(chat.context)
            url = reverse("assistant_conversation_rename", args=[chat.pk])
            self.assertEqual(self.client.get(url).status_code, 405)
            self.assertEqual(self.client.post(url, {"title": " "}).status_code, 400)
            self.assertEqual(self.client.post(url, {"title": "x" * 121}).status_code, 400)
            response = self.client.post(url, {"title": "  Анализ кассы  "})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["conversation"]["title"], "Анализ кассы")
            chat.refresh_from_db()
            self.assertEqual(chat.context, {**before, "title": "Анализ кассы"})
            self.assertEqual(self.client.get(reverse("assistant_conversation_detail", args=[chat.pk])).json()["conversation"]["title"], "Анализ кассы")
            other = get_user_model().objects.create_superuser("rename-other", "rename@example.test", "fixture")
            self.client.force_login(other)
            self.assertEqual(self.client.post(url, {"title": "Чужая беседа"}).status_code, 404)
            chat.refresh_from_db()
            self.assertEqual(chat.context["title"], "Анализ кассы")
