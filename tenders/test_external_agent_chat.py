"""Unified integration and generic transport regression; no live inference."""
import hashlib
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from core.models import ExternalAgentConnection, ExternalMCPGrant, ExternalMCPCall
from core.external_agent_access import configuration, engine_key, _cipher
from core.mcp_journal import record_call
from mysite.external_mcp import _grant
from .chat_conversations import create_conversation, respond, serialize_debug_journal, clear_conversations
from .chat_errors import ChatEngineError
from .chat_usage import dialogue_usage
from .external_agent_chat import parse_completion, public_addresses, request_completion


URL = "https://agent.example.com/v1"
TOKEN = "fixture-not-a-real-token"
ENV = {"PSADMIN_MANUAL_SYNC_UI": "1", "PSADMIN_LOCAL_HERMES_RETIRED": "1"}


class ExternalAgentTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("external-owner", password="fixture")
        self.other = get_user_model().objects.create_superuser("external-other", password="fixture")
        self.client.force_login(self.owner)
        self.url = reverse("assistant_center") + "?section=integrations"

    def issue(self, name, **extra):
        response = self.client.post(self.url, {"action": "issue", "name": name,
            "days": "unlimited", "tools": ["read_cash_transactions"], **extra}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["new_token"])
        return ExternalMCPGrant.objects.get(pk=response.context["new_grant_id"]), response.context["new_token"]

    def save(self, grant, **extra):
        return self.client.post(self.url, {"action": "api_save", "grant_id": grant.pk,
            "api_url": URL, "api_token": TOKEN, **extra}, secure=True)

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_one_card_two_agents_and_stable_identity(self, enabled):
        with patch.dict("os.environ", ENV, clear=True):
            first, raw = self.issue("Agent A")
            second, raw2 = self.issue("Agent B", api_url="https://other.example.com/v1", api_token=TOKEN, api_model="default")
            first_digest = first.digest
            self.assertEqual(self.save(first).status_code, 302)
            first.refresh_from_db()
            self.assertEqual(first.digest, first_digest)
            self.assertEqual(_grant("Bearer " + raw)[1], self.owner.pk)
            self.assertEqual(_grant("Bearer " + raw2)[1], self.owner.pk)
            item = ExternalAgentConnection.objects.get(grant=first)
            self.assertNotIn(TOKEN.encode(), bytes(item.encrypted_token))
            self.assertNotContains(self.client.get(self.url, secure=True), TOKEN)
            self.assertEqual(configuration(self.owner, engine_key(first.pk)), (URL + "/chat/completions", TOKEN, ""))
            self.assertIsNone(configuration(self.other, engine_key(first.pk)))
            self.assertEqual(ExternalMCPGrant.objects.count(), 2)
            self.assertEqual(ExternalAgentConnection.objects.count(), 2)
            new = reverse("assistant_conversation_new")
            first_response = self.client.post(new, {"mode": engine_key(first.pk)})
            self.assertEqual(first_response.status_code, 201)
            self.assertEqual(first_response.json()["mode_labels"], {engine_key(first.pk): "Agent A", engine_key(second.pk): "Agent B"})
            chat = create_conversation(self.owner)
            self.assertEqual(chat.context["integration_id"], first.pk)
            metric = {"model": "fixture", "duration_ms": 500, "input_tokens": 20, "output_tokens": 10,
                      "total_tokens": 30, "finish_reason": "length"}
            with patch("tenders.external_agent_chat.request_completion", return_value=("Ответ", metric)) as call:
                respond(chat, self.owner, "Первый")
                messages = respond(chat, self.owner, "Второй")
                self.assertIn("psadmin_turn_ref=", call.call_args.args[1][0]["content"])
                self.assertEqual(call.call_args.args[1][1:], [{"role": "user", "content": "Первый"},
                    {"role": "assistant", "content": "Ответ"}, {"role": "user", "content": "Второй"}])
                self.assertEqual(dialogue_usage(messages)["total_tokens"], 60)
                self.assertEqual(serialize_debug_journal(chat)[-1]["output"]["integration_id"], first.pk)
            page = self.client.get(reverse("assistant_center") + f"?section=usage&grant={first.pk}", secure=True)
            self.assertEqual(page.context["usage_totals"]["turns"], 2)
            self.assertEqual(page.context["usage_totals"]["total_tokens"], 60)
            self.assertEqual(self.client.post(new, {"mode": engine_key(second.pk)}).status_code, 201)
            with self.assertRaises(ChatEngineError):
                respond(chat, self.owner, "Wrong integration")
            self.client.force_login(self.other)
            self.assertEqual(self.save(first).status_code, 403)
            self.assertEqual(self.client.post(new, {"mode": engine_key(first.pk)}).status_code, 409)
            self.client.force_login(self.owner)
            self.client.post(new, {"mode": engine_key(first.pk)})
            with patch("tenders.external_agent_chat.request_completion", side_effect=ChatEngineError("unknown")) as call:
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.owner, "Сбой")
                with self.assertRaises(ChatEngineError):
                    respond(chat, self.owner, "Повтор")
                self.assertEqual(call.call_count, 1)
            clear_conversations(self.owner)
            chat.refresh_from_db()
            self.assertEqual(chat.status, "archived")
            self.client.post(self.url, {"action": "revoke", "grant_id": first.pk}, secure=True)
            self.assertIsNone(configuration(self.owner, engine_key(first.pk)))
            self.assertIsNone(_grant("Bearer " + raw))

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_explicit_sheet_printing_learning_across_new_conversations(self, enabled):
        from core.models import AssistantMemory, AssistantProfile
        with patch.dict("os.environ", ENV, clear=True):
            grant, _ = self.issue("Learning", api_url=URL, api_token=TOKEN)
            AssistantProfile.objects.create(grant=grant, proactivity="off")
            self.client.post(reverse("assistant_conversation_new"), {"mode": engine_key(grant.pk)})
            chat = create_conversation(self.owner)
            rule = "Листовая печать: разные товары — отдельные запуски с отдельной подготовкой."
            reply = 'Итого 2165,95 руб.\nPSADMIN_MEMORY: ' + json.dumps({"text": rule, "reason": "explicit"}, ensure_ascii=False)
            with patch("tenders.external_agent_chat.request_completion", return_value=(reply, {"model": "fixture"})):
                messages = respond(chat, self.owner, "Зафиксируй, что разные товары — разные запуски.")
            draft = next(m for m in messages if m["kind"] == "confirmation_required")
            self.assertEqual(draft["data"]["text"], rule)
            self.assertFalse(AssistantMemory.objects.exists())
            self.assertFalse(any("PSADMIN_MEMORY:" in m["text"] for m in messages))
            url = reverse("assistant_conversation_action_confirm", args=[chat.pk, draft["id"]])
            saved = self.client.post(url, {"accept": "yes", "knowledge_text": rule}, secure=True)
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertEqual(AssistantMemory.objects.get(owner=self.owner).text, rule)
            fresh = create_conversation(self.owner)
            with patch("tenders.external_agent_chat.request_completion", return_value=("Два запуска", {"model": "fixture"})) as call:
                respond(fresh, self.owner, "Рассчитай листовки и наклейки.")
                self.assertIn(rule, call.call_args.args[1][0]["content"])

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_pending_config_explicit_adoption_and_mcp_only(self, enabled):
        with patch.dict("os.environ", ENV, clear=True):
            first, raw = self.issue("Existing grant")
            pending = ExternalAgentConnection.objects.create(owner=self.owner, base_url=URL,
                encrypted_token=_cipher(self.owner.pk).encrypt(TOKEN.encode()))
            self.assertIsNone(configuration(self.owner, engine_key(first.pk)))
            self.assertContains(self.client.get(self.url, secure=True), "Привязать прежний API")
            response = self.client.post(self.url, {"action": "api_adopt", "grant_id": first.pk,
                "connection_id": pending.pk}, secure=True)
            self.assertEqual(response.status_code, 302)
            pending.refresh_from_db()
            self.assertEqual(pending.grant_id, first.pk)
            self.assertEqual(configuration(self.owner, engine_key(first.pk))[1], TOKEN)
            self.client.post(self.url, {"action": "api_remove", "grant_id": first.pk}, secure=True)
            self.assertIsNone(configuration(self.owner, engine_key(first.pk)))
            self.assertIsNotNone(_grant("Bearer " + raw))
            self.assertEqual(ExternalMCPGrant.objects.count(), 1)

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_bad_api_does_not_create_grant_or_reuse_token_on_url_change(self, enabled):
        with patch.dict("os.environ", ENV, clear=True):
            invalid = self.client.post(self.url, {"action": "issue", "name": "Bad", "days": "7",
                "tools": ["read_cash_transactions"], "api_url": "https://127.0.0.1/v1", "api_token": TOKEN}, secure=True)
            self.assertEqual(invalid.status_code, 200)
            self.assertFalse(ExternalMCPGrant.objects.exists())
            grant, _ = self.issue("Valid", api_url=URL, api_token=TOKEN)
            self.assertEqual(self.save(grant, api_url="https://other.example.com/v1", api_token="").status_code, 200)
            self.assertEqual(configuration(self.owner, engine_key(grant.pk))[0], URL + "/chat/completions")
            self.assertEqual(self.save(grant, api_token="", api_model="new-model").status_code, 302)
            self.assertEqual(configuration(self.owner, engine_key(grant.pk))[2], "new-model")

    def test_transport_public_dns_and_usage(self):
        private = [(2, 1, 6, "", ("127.0.0.1", 443))]
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("tenders.external_agent_chat.socket.getaddrinfo", return_value=private + public):
            with self.assertRaises(ValueError):
                public_addresses("agent.example.com")
            with patch("tenders.external_agent_chat.PinnedHTTPSConnection") as conn:
                with self.assertRaises(ChatEngineError):
                    request_completion((URL + "/chat/completions", TOKEN, ""), [{"role": "user", "content": "x"}])
                conn.assert_not_called()
        with patch("tenders.external_agent_chat.socket.getaddrinfo", return_value=public), patch("tenders.external_agent_chat.PinnedHTTPSConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"model": "fixture", "choices": [{"message": {"content": "ok"},
                "finish_reason": "length"}], "usage": {"prompt_tokens": 20, "completion_tokens": 10,
                "total_tokens": 30, "prompt_tokens_details": {"cached_tokens": 0}}}).encode()
            answer, metrics = request_completion((URL + "/chat/completions", TOKEN, ""), [{"role": "user", "content": "x"}])
            self.assertEqual((answer, metrics["cache_read_tokens"], metrics["finish_reason"]), ("ok", 0, "length"))
            conn.assert_called_once_with("agent.example.com", ["93.184.216.34"])
            self.assertNotIn("model", json.loads(conn.return_value.request.call_args.kwargs["body"]))
            response.status = 302
            with self.assertRaises(ChatEngineError):
                request_completion((URL + "/chat/completions", TOKEN, "model"), [])
            self.assertEqual(conn.return_value.request.call_count, 2)

    def test_mcp_journal_is_grant_bound(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        grant = ExternalMCPGrant.objects.create(owner=self.owner, name="fixture", digest=digest, tools=["read_cash_transactions"])
        record_call(digest, json.dumps({"method": "tools/list"}).encode(), 200, b"{}", 2)
        record_call(digest, json.dumps({"method": "tools/call", "params": {"name": "read_cash_transactions",
            "arguments": {"limit": 5}}}).encode(), 200, b'{"result":{"rows":[{"id":145}]}}', 10)
        call = ExternalMCPCall.objects.get(grant=grant)
        self.assertEqual(json.loads(call.arguments), {"limit": 5})
        self.assertEqual(json.loads(call.result)["result"]["rows"][0]["id"], 145)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.url, secure=True), "read_cash_transactions")

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_cash_action_turn_ref_only_available_during_completion(self, enabled):
        import re
        from core.mcp_access import PILOT_CASH_CREATE
        from tenders.external_action_pilot import turn_digest, ExternalActionBridge, REF_FIELD
        from cash.models import CashTransaction
        with patch.dict("os.environ", ENV, clear=True):
            grant, raw = self.issue("Pilot", tools=["read_cash_transactions", PILOT_CASH_CREATE],
                                    api_url=URL, api_token=TOKEN)
            self.client.post(reverse("assistant_conversation_new"), {"mode": engine_key(grant.pk)})
            chat = create_conversation(self.owner)
            def fake_completion(config, messages):
                self.assertEqual(messages[0]["role"], "system")
                ref = re.search(r"psadmin_turn_ref=([0-9a-f]{32})", messages[0]["content"])[1]
                stored = type(chat).objects.get(pk=chat.pk)
                self.assertEqual(stored.context["external_turn_ref_digest"], turn_digest(ref))
                bridge = ExternalActionBridge(actor_id=self.owner.pk, digest=grant.digest,
                                               allowed_tools=_grant("Bearer " + raw)[2])
                result = bridge.call_tool(PILOT_CASH_CREATE, {"operation_date": "2026-12-09", "account": "cash",
                    "direction": "expense", "amount": 100, "reason": "test", REF_FIELD: ref})
                self.assertEqual(result["status"], "waiting_confirmation")
                return "Подтвердите расход в PSADMIN.", {"model": "fixture"}
            with patch("tenders.external_agent_chat.request_completion", side_effect=fake_completion):
                messages = respond(chat, self.owner, "Создай расход 100 рублей")
            chat.refresh_from_db()
            self.assertEqual(chat.context["external_turn"], "done")
            self.assertNotIn("external_turn_ref_digest", chat.context)
            self.assertTrue(any(m["kind"] == "confirmation_required" for m in messages))
            self.assertFalse(CashTransaction.objects.exists())

    def test_mcp_correlation_requires_exact_active_grant_and_turn(self):
        from datetime import timedelta
        from django.utils import timezone
        from core.mcp_correlation import verified_conversation_id, JournalBridge
        from core.models import ExternalMCPGrant
        from tenders.models import OwnerInteraction
        from tenders.external_action_pilot import turn_digest
        from unittest.mock import Mock
        from django.contrib.auth import get_user_model
        actor = get_user_model().objects.create_superuser("journal-actor", password="x")
        grant = ExternalMCPGrant.objects.create(owner=actor, name="Journal", digest="f"*64, tools=["read_cash_transactions"])
        ref = "a"*32
        ctx = {"kind":"assistant_conversation", "owner_id":actor.pk, "integration_id":grant.pk,
               "external_turn":"running", "external_turn_ref_digest":turn_digest(ref),
               "external_turn_started_at":timezone.now().isoformat()}
        chat = OwnerInteraction.objects.create(question="Journal", status="open", engine_key=f"external:{grant.pk}", context=ctx)
        self.assertEqual(verified_conversation_id(grant.digest, ref), chat.pk)
        self.assertIsNone(verified_conversation_id("e"*64, ref))
        self.assertIsNone(verified_conversation_id(grant.digest, "b"*32))
        chat.context["external_turn_started_at"] = (timezone.now()-timedelta(minutes=6)).isoformat()
        chat.save(update_fields=["context"])
        self.assertIsNone(verified_conversation_id(grant.digest, ref))
        bridge = Mock()
        wrapper = JournalBridge(bridge)
        wrapper.call_tool("read_cash_transactions", {"plan":{"fields":["id"]}, "psadmin_turn_ref":ref})
        bridge.call_tool.assert_called_once_with("read_cash_transactions", {"plan":{"fields":["id"]}})
