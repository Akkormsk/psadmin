from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .assistant_center import chat_settings
from .models import AssistantProfile, AssistantSkill, ExternalAgentConnection, ExternalMCPGrant
from .timeweb_management import agent_id, ManagementError, management_cipher, publish


class AssistantCenterTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("owner-control", "owner@example.com", "password")
        self.grant = ExternalMCPGrant.objects.create(owner=self.owner, name="Timeweb", digest="a"*64, tools=["read_calculator_settings"])
        self.connection = ExternalAgentConnection.objects.create(owner=self.owner, grant=self.grant, base_url="https://agent.timeweb.cloud/api/v1/cloud-ai/agents/123/v1", encrypted_token=b"existing-secret", api_model="openai/gpt-6-luna")
        self.client.force_login(self.owner)
        self.url = reverse("assistant_center") + f"?grant={self.grant.pk}&section=skills"

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_draft_edit_and_credentials_untouched(self, enabled):
        self.assertEqual(self.client.post(self.url, {"action":"sheet_draft"}).status_code, 302)
        skill = AssistantSkill.objects.get()
        self.assertEqual(skill.revision, 1)
        self.assertFalse(skill.remote_enabled)
        self.assertEqual(self.client.post(self.url, {"action":"skill_save", "skill_id":skill.pk, "revision":1, "name":skill.name, "when_to_use":skill.when_to_use, "instruction":"Новое правило"}).status_code, 302)
        skill.refresh_from_db()
        self.assertEqual(skill.revision, 2)
        self.assertEqual(skill.history[0]["revision"], 1)
        self.connection.refresh_from_db()
        self.grant.refresh_from_db()
        self.assertEqual(bytes(self.connection.encrypted_token), b"existing-secret")
        self.assertEqual(self.grant.digest, "a"*64)
        self.assertEqual(self.grant.tools, ["read_calculator_settings"])

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_settings_scope_and_proactivity(self, enabled):
        self.assertEqual(self.client.post(self.url, {"action":"instructions","instructions":"Используй штатный калькулятор."}).status_code, 302)
        self.assertEqual(self.client.post(self.url, {"action":"proactivity","proactivity":"important"}).status_code, 302)
        self.assertIn("не более одного", chat_settings(self.grant.pk))
        self.assertIn("штатный калькулятор", chat_settings(self.grant.pk))
        another = get_user_model().objects.create_superuser("other-control", "other@example.com", "password")
        self.client.force_login(another)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    @patch("core.timeweb_management.api")
    def test_native_create_connect_verify(self, api):
        profile = AssistantProfile.objects.create(grant=self.grant, management_agent_id="123", management_token=management_cipher(self.owner.pk).encrypt(b"management"))
        skill = AssistantSkill.objects.create(profile=profile, name="Skill", when_to_use="For test", instruction="Rules")
        api.side_effect = [{"agent":{"id":123,"access_id":"123"}}, {"skill":{"id":456,"current_version":1}}, {}, {"agent_skills":[{"skill_id":456,"is_connected":True,"is_enabled":True,"pinned_version":1}]}]
        publish(profile, skill, self.connection.base_url)
        skill.refresh_from_db()
        self.assertEqual(skill.remote_id, "456")
        self.assertTrue(skill.remote_enabled)
        self.assertEqual(skill.published_revision, 1)
        self.assertEqual(api.call_args_list[1].args[0:3], ("management","POST","/skills"))
        self.assertEqual(api.call_args_list[2].args[3], {"skill_ids":[456]})
        with self.assertRaises(ManagementError):
            agent_id("https://example.com/api/v1/cloud-ai/agents/123/v1")

    @patch("core.timeweb_management.api")
    def test_uncertain_create_blocks_repeat(self, api):
        from .timeweb_management import UncertainManagementError
        profile = AssistantProfile.objects.create(grant=self.grant, management_agent_id="123", management_token=management_cipher(self.owner.pk).encrypt(b"management"))
        skill = AssistantSkill.objects.create(profile=profile, name="Skill", when_to_use="For test", instruction="Rules")
        api.side_effect = [{"agent":{"id":123,"access_id":"123"}}, UncertainManagementError("Uncertain")]
        with self.assertRaises(UncertainManagementError):
            publish(profile, skill, self.connection.base_url)
        skill.refresh_from_db()
        self.assertTrue(skill.sync_uncertain)
        with self.assertRaises(ManagementError):
            publish(profile, skill, self.connection.base_url)
        self.assertEqual(api.call_count, 2)

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_integrations_moved_and_proactivity_grouped(self, enabled):
        old = reverse("data") + "?tab=integrations"
        new = reverse("assistant_center") + "?section=integrations"
        self.assertRedirects(self.client.get(old, secure=True), new, fetch_redirect_response=False)
        self.assertEqual(self.client.post(old, {"action": "revoke", "grant_id": self.grant.pk}, secure=True).status_code, 405)
        self.assertNotContains(self.client.get(reverse("data"), secure=True), "?tab=integrations")
        self.assertContains(self.client.get(new, secure=True), f'id="integration-{self.grant.pk}"')
        page = self.client.get(reverse("assistant_center") + f"?section=instructions&grant={self.grant.pk}", secure=True)
        self.assertContains(page, "Проактивность и обучение")
        self.assertNotContains(page, "section=proactivity")
        self.grant.refresh_from_db()
        self.assertIsNone(self.grant.revoked_at)

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_embedded_settings_use_same_origin_and_keep_workspace_on_save(self, enabled):
        url = reverse("assistant_center") + f"?section=instructions&grant={self.grant.pk}&workspace=1"
        response = self.client.get(url, secure=True)
        self.assertEqual(response.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertContains(response, "assistant-center--embedded")
        self.assertNotContains(response, 'id="assistant-launcher"')
        saved = self.client.post(url, {"action":"instructions","instructions":"Проверка"}, secure=True)
        self.assertEqual(saved.status_code, 302)
        self.assertIn("workspace=1", saved.headers["Location"])
        self.assertContains(self.client.get(saved.headers["Location"], secure=True), "Проверка")
        home = self.client.get(reverse("data"), secure=True)
        self.assertContains(home, 'id="assistant-settings-frame"')
        for section in ("agent","instructions","skills","integrations","memory","tools","usage","interface"):
            self.assertContains(home, 'data-assistant-section="' + section + '"')
        self.assertNotContains(home, "Все настройки ассистента →")

    def test_initial_settings_only_for_existing_prod_agent_without_profile(self):
        from .assistant_initial_settings import initialize_timeweb_luna, PROD_AGENT_URL, INITIAL_INSTRUCTIONS
        self.assertIn("skipped", initialize_timeweb_luna())
        # Explicitly use the intended ID in the test, independent of sequence state.
        grant = ExternalMCPGrant.objects.filter(pk=1).first()
        if grant is None:
            grant = ExternalMCPGrant.objects.create(pk=1, owner=self.owner, name="Timeweb Luna", digest="b"*64, tools=["read_calculator_settings"])
            connection = ExternalAgentConnection.objects.create(owner=self.owner, grant=grant, base_url=PROD_AGENT_URL, encrypted_token=b"preserved-secret")
        else:
            grant.name = "Timeweb Luna"
            grant.save(update_fields=["name"])
            connection = grant.agent_connection
            connection.base_url = PROD_AGENT_URL
            connection.save(update_fields=["base_url"])
        encrypted = bytes(connection.encrypted_token)
        digest = grant.digest
        self.assertEqual(initialize_timeweb_luna(), "initialized")
        profile = AssistantProfile.objects.get(grant=grant)
        self.assertEqual(profile.instructions, INITIAL_INSTRUCTIONS)
        self.assertEqual(profile.proactivity, "important")
        profile.instructions = ""
        profile.proactivity = "off"
        profile.save()
        self.assertIn("preserved", initialize_timeweb_luna())
        profile.refresh_from_db()
        self.assertEqual(profile.instructions, "")
        self.assertEqual(profile.proactivity, "off")
        connection.refresh_from_db()
        grant.refresh_from_db()
        self.assertEqual(bytes(connection.encrypted_token), encrypted)
        self.assertEqual(grant.digest, digest)

    @patch("core.timeweb_management.existing_token", return_value="existing-api")
    @patch("core.timeweb_management.api")
    def test_reuse_existing_key_resolves_management_id(self, api, existing):
        from .timeweb_management import save_management
        profile = AssistantProfile.objects.create(grant=self.grant)
        self.connection.base_url = "https://agent.timeweb.cloud/api/v1/cloud-ai/agents/abc-def/v1"
        self.connection.save(update_fields=["base_url"])
        api.side_effect = [
            {"agents":[{"id":987,"access_id":"other"},{"id":432,"access_id":"abc-def"}]},
            {"agent":{"id":432,"access_id":"abc-def"}},
            {"agent_skills":[]},
        ]
        save_management(profile, self.connection.base_url)
        profile.refresh_from_db()
        self.assertEqual(profile.management_agent_id, "432")
        self.assertEqual(bytes(profile.management_token), b"")
        self.assertEqual(api.call_args_list[1].args[0:3], ("existing-api","GET","/agents/432"))
        self.connection.refresh_from_db()
        self.assertEqual(bytes(self.connection.encrypted_token), b"existing-secret")

    @patch("core.timeweb_management.api")
    def test_wrong_agent_is_never_modified(self, api):
        profile = AssistantProfile.objects.create(grant=self.grant, management_agent_id="123", management_token=management_cipher(self.owner.pk).encrypt(b"management"))
        skill = AssistantSkill.objects.create(profile=profile, name="Skill", when_to_use="Test", instruction="Rules")
        api.return_value = {"agent":{"id":123,"access_id":"different"}}
        with self.assertRaises(ManagementError):
            publish(profile, skill, self.connection.base_url)
        self.assertEqual(api.call_count, 1)

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_tool_switches_do_not_change_explicit_grants_or_credentials(self, enabled):
        url = reverse("assistant_center") + f"?grant={self.grant.pk}&section=tools"
        page = self.client.get(url, secure=True)
        self.assertContains(page, "Чтение данных")
        self.assertContains(page, "Права сотрудников")
        self.assertEqual(self.client.post(url, {"action": "tool_switches", "write_enabled": "on"}, secure=True).status_code, 302)
        profile = AssistantProfile.objects.get(grant=self.grant)
        self.assertFalse(profile.read_enabled)
        self.assertTrue(profile.write_enabled)
        self.grant.refresh_from_db()
        self.connection.refresh_from_db()
        self.assertEqual(self.grant.tools, ["read_calculator_settings"])
        self.assertEqual(bytes(self.connection.encrypted_token), b"existing-secret")
        self.assertEqual(self.client.post(url, {"action": "tool_switches", "read_enabled": "on", "write_enabled": "on"}, secure=True).status_code, 302)
        profile.refresh_from_db()
        self.assertTrue(profile.read_enabled)
        manager = get_user_model().objects.create_user("manager-control", password="password")
        self.client.force_login(manager)
        self.assertEqual(self.client.post(url, {"action": "tool_switches"}, secure=True).status_code, 403)

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_usage_journal_scopes_conversation_and_keeps_unknown_cost(self, enabled):
        from tenders.models import OwnerInteraction, OwnerFeedbackEvent
        from .models import ExternalMCPCall
        import json
        ctx = {"kind":"assistant_conversation", "owner_id":self.owner.pk, "integration_id":self.grant.pk, "title":"Диагностика"}
        conv = OwnerInteraction.objects.create(question="Диагностика", context=ctx, engine_key=f"external:{self.grant.pk}", status="archived")
        OwnerFeedbackEvent.objects.create(interaction=conv, scope="assistant_conversation", raw_text="Ответ", payload={"role":"assistant","data":{"external_usage":{"input_tokens":123,"output_tokens":7,"total_tokens":130,"duration_ms":1000}}})
        ExternalMCPCall.objects.create(grant=self.grant, conversation_id=conv.pk, tool="read_calculator_settings", arguments="{}", result="{}", status=200, duration_ms=2)
        ExternalMCPCall.objects.create(grant=self.grant, tool="unlinked", arguments="{}", result="{}", status=200, duration_ms=2)
        url = reverse("assistant_center") + f"?section=usage&grant={self.grant.pk}&conversation={conv.pk}"
        self.assertContains(self.client.get(url, secure=True), "Копировать JSON")
        response = self.client.get(url + "&format=json", secure=True)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["usage"]["total_tokens"], 130)
        self.assertIsNone(data["usage"]["actual_rub"])
        self.assertEqual(data["mcp_journal"]["scope"], "conversation")
        self.assertEqual(len(data["mcp_journal"]["calls"]), 1)
        self.assertEqual(data["mcp_journal"]["calls"][0]["tool"], "read_calculator_settings")
        self.assertEqual(data["messages"][0]["text"], "Ответ")
        another = get_user_model().objects.create_superuser("usage-other", "other@usage.test", "password")
        other = OwnerInteraction.objects.create(question="Private", context={**ctx,"owner_id":another.pk}, engine_key=conv.engine_key, status="open")
        self.assertEqual(self.client.get(reverse("assistant_center") + f"?section=usage&grant={self.grant.pk}&conversation={other.pk}&format=json", secure=True).status_code, 404)
        self.client.force_login(another)
        self.assertEqual(self.client.get(url + "&format=json", secure=True).status_code, 404)

    @patch("core.external_agent_access.enabled", return_value=True)
    def test_owner_memory_shared_between_own_integrations_not_other_owners(self, enabled):
        from .models import AssistantMemory
        from .assistant_center import chat_settings
        url = reverse("assistant_center") + "?section=memory"
        self.assertContains(self.client.get(url, secure=True), "Пока нет сохранённых фактов")
        self.assertEqual(self.client.post(url, {"action":"memory_add","text":"Отчёты сначала итог."}, secure=True).status_code, 302)
        fact = AssistantMemory.objects.get(owner=self.owner)
        second = ExternalMCPGrant.objects.create(owner=self.owner, name="Second", digest="b"*64, tools=["read_calculator_settings"])
        self.assertIn(fact.text, chat_settings(self.grant.pk))
        self.assertIn(fact.text, chat_settings(second.pk))
        other = get_user_model().objects.create_superuser("other-memory", "other@memory.test", "password")
        other_grant = ExternalMCPGrant.objects.create(owner=other, name="Other", digest="c"*64, tools=["read_calculator_settings"])
        self.assertNotIn(fact.text, chat_settings(other_grant.pk))
        self.client.force_login(other)
        self.assertNotContains(self.client.get(url, secure=True), fact.text)
        self.assertEqual(self.client.post(url, {"action":"memory_delete","memory_id":fact.pk}, secure=True).status_code, 404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.post(url, {"action":"memory_add","text":fact.text}, secure=True), "Этот факт уже сохранён")
        self.assertEqual(self.client.post(url, {"action":"memory_edit","memory_id":fact.pk,"text":"Новый факт"}, secure=True).status_code, 302)
        self.assertIn("Новый факт", chat_settings(second.pk))
        self.assertEqual(self.client.post(url, {"action":"memory_delete","memory_id":fact.pk}, secure=True).status_code, 302)
        self.assertNotIn("Новый факт", chat_settings(second.pk))
