"""Offline managed-agent contract: no inference or real credential."""
import hashlib
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import TimewebAgentConnection, ExternalMCPGrant, ExternalMCPCall
from core.timeweb_access import save_connection, configuration
from core.mcp_journal import record_call
from .chat_conversations import create_conversation, respond, serialize_debug_journal
from .chat_errors import ChatEngineError
from .chat_usage import dialogue_usage
from .timeweb_chat import parse_completion


URL = "https://agent.timeweb.cloud/api/v1/cloud-ai/agents/12345678-1234-1234-1234-123456789abc/v1"
TOKEN = "fixture-not-a-real-token"
ENV = {"PSADMIN_MANUAL_SYNC_UI": "1", "PSADMIN_LOCAL_HERMES_RETIRED": "1"}


class TimewebChatTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("tw-owner", password="fixture")
        self.other = get_user_model().objects.create_superuser("tw-other", password="fixture")
        self.client.force_login(self.owner)

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_credentials_and_engine_history(self, enabled):
        with patch.dict("os.environ", ENV, clear=True):
            url = reverse("data") + "?tab=integrations"
            self.assertEqual(self.client.post(url, {"action": "timeweb_save", "timeweb_url": URL,
                "timeweb_token": TOKEN}, secure=True).status_code, 302)
            item = TimewebAgentConnection.objects.get()
            self.assertNotIn(TOKEN.encode(), bytes(item.encrypted_token))
            self.assertNotContains(self.client.get(url, secure=True), TOKEN)
            self.assertEqual(configuration(self.owner), (URL + "/chat/completions", TOKEN))
            self.assertIsNone(configuration(self.other))
            self.assertEqual(self.client.post(reverse("assistant_conversation_new"), {"mode": "timeweb"}).status_code, 201)
            chat = create_conversation(self.owner)
            self.assertEqual(chat.engine_key, "timeweb")
            metric = {"model": "fixture-haiku", "duration_ms": 1000, "input_tokens": 20,
                      "output_tokens": 10, "total_tokens": 30, "finish_reason": "length"}
            with patch("tenders.timeweb_chat.request_completion", return_value=("Ответ", metric)) as call:
                respond(chat, self.owner, "Первый")
                messages = respond(chat, self.owner, "Второй")
                self.assertEqual(call.call_args.args[1], [{"role": "user", "content": "Первый"},
                    {"role": "assistant", "content": "Ответ"}, {"role": "user", "content": "Второй"}])
                self.assertEqual(dialogue_usage(messages)["total_tokens"], 60)
                self.assertIsNone(dialogue_usage(messages)["cache_read_tokens"])
                self.assertEqual(serialize_debug_journal(chat)[-1]["output"]["finish_reason"], "length")
            self.client.force_login(self.other)
            self.assertEqual(self.client.post(reverse("assistant_conversation_new"), {"mode": "timeweb"}).status_code, 409)
            self.client.force_login(self.owner)
            with patch("tenders.timeweb_chat.request_completion", side_effect=ChatEngineError("unknown")) as call:
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.owner, "Сбой")
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.owner, "Повтор")
                self.assertEqual(call.call_count, 1)
            self.assertEqual(self.client.post(reverse("assistant_conversation_new"), {"mode": "legacy"}).status_code, 201)

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_credential_validation_and_disable(self, enabled):
        with self.assertRaises(ValueError):
            save_connection(self.owner, "https://example.test/v1", TOKEN)
        save_connection(self.owner, URL, TOKEN)
        with patch("mysite.external_mcp._enabled", return_value=False):
            self.assertIsNone(configuration(self.owner))
        response = self.client.post(reverse("data") + "?tab=integrations", {"action": "timeweb_remove"}, secure=True)
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(configuration(self.owner))

    def test_usage_and_mcp_journal(self):
        answer, metrics = parse_completion({"id": "fixture", "model": "haiku", "choices": [{
            "message": {"content": "Ответ"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30,
                      "prompt_tokens_details": {"cached_tokens": 0}}}, 500)
        self.assertEqual((answer, metrics["cache_read_tokens"], metrics["finish_reason"]), ("Ответ", 0, "length"))
        self.assertIsNone(metrics["cache_write_tokens"])
        digest = hashlib.sha256(b"fixture").hexdigest()
        grant = ExternalMCPGrant.objects.create(owner=self.owner, name="fixture", digest=digest, tools=["read_cash_transactions"])
        record_call(digest, json.dumps({"method": "tools/list"}).encode(), 200, b"{}", 2)
        record_call(digest, json.dumps({"method": "tools/call", "params": {
            "name": "read_cash_transactions", "arguments": {"limit": 5}}}).encode(), 200,
            b'{"result":{"rows":[{"id":145}]}}', 10)
        call = ExternalMCPCall.objects.get(grant=grant)
        self.assertEqual(json.loads(call.arguments), {"limit": 5})
        self.assertEqual(json.loads(call.result)["result"]["rows"][0]["id"], 145)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("data") + "?tab=integrations", secure=True), "read_cash_transactions")
