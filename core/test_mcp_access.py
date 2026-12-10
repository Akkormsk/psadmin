import hashlib
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from core.models import ExternalMCPGrant
from mysite.external_mcp import _grant


class ManagedMCPGrantTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("mcp-owner", password="test")
        self.manager = get_user_model().objects.create_user("mcp-manager", password="test")
        self.url = reverse("assistant_center") + "?section=integrations"

    def test_manager_cannot_access_data(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("data"), secure=True).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "issue"}, secure=True).status_code, 403)

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_create_and_revoke(self, enabled):
        self.client.force_login(self.owner)
        response = self.client.post(self.url, {"action": "issue", "name": "Timeweb",
            "days": "7", "tools": ["read_cash_transactions"]}, secure=True)
        self.assertEqual(response.status_code, 200)
        token = response.context["new_token"]
        grant = ExternalMCPGrant.objects.get()
        self.assertEqual(grant.digest, hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(_grant("Bearer " + token)[2], {"read_cash_transactions", "describe_read"})
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(self.client.get(self.url, secure=True), token)
        self.client.post(self.url, {"action": "revoke", "grant_id": grant.pk}, secure=True)
        self.assertIsNone(_grant("Bearer " + token))

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_invalid_scope(self, enabled):
        self.client.force_login(self.owner)
        self.client.post(self.url, {"action": "issue", "name": "Invalid",
            "days": "7", "tools": ["action_unregistered_example"]}, secure=True)
        self.assertFalse(ExternalMCPGrant.objects.exists())

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_unlimited_explicit_read_scope_and_revoke(self, enabled):
        from core.mcp_access import read_options
        self.client.force_login(self.owner)
        tools = [name for name, label in read_options(self.owner)]
        self.assertTrue(tools)
        page = self.client.get(self.url, secure=True)
        self.assertContains(page, 'id="mcp-select-all"')
        self.assertContains(page, 'value="unlimited"')
        response = self.client.post(self.url, {"action": "issue", "name": "All READ",
            "days": "unlimited", "tools": tools}, secure=True)
        token = response.context["new_token"]
        grant = ExternalMCPGrant.objects.get()
        self.assertIsNone(grant.expires_at)
        self.assertEqual(set(grant.tools), set(tools))
        self.assertEqual(_grant("Bearer " + token)[2], set(tools) | {"describe_read"})
        self.assertContains(self.client.get(self.url, secure=True), "Бессрочно")
        self.client.post(self.url, {"action": "revoke", "grant_id": grant.pk}, secure=True)
        self.assertIsNone(_grant("Bearer " + token))


    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_secure_browser_csrf_issue_and_revoke(self, enabled):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        page = browser.get(self.url, secure=True)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["Referrer-Policy"], "same-origin")
        csrf = browser.cookies["csrftoken"].value
        payload = {"action": "issue", "name": "Browser", "days": "7",
                   "tools": ["read_cash_transactions"], "csrfmiddlewaretoken": csrf}
        self.assertEqual(browser.post(self.url, payload, secure=True).status_code, 403)
        self.assertFalse(ExternalMCPGrant.objects.exists())
        referer = "https://testserver" + self.url
        self.assertEqual(browser.post(self.url, payload, secure=True,
            HTTP_REFERER="https://foreign.example/").status_code, 403)
        issued = browser.post(self.url, payload, secure=True, HTTP_REFERER=referer)
        self.assertEqual(issued.status_code, 200)
        token = issued.context["new_token"]
        grant = ExternalMCPGrant.objects.get()
        self.assertIsNotNone(_grant("Bearer " + token))
        revoked = browser.post(self.url, {"action": "revoke", "grant_id": grant.pk,
            "csrfmiddlewaretoken": csrf}, secure=True, HTTP_REFERER=referer)
        self.assertEqual(revoked.status_code, 302)
        self.assertIsNone(_grant("Bearer " + token))


    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_edit_all_permissions_preserves_identity_and_collapsed_card(self, enabled):
        from core.mcp_access import read_options
        from core.models import ExternalAgentConnection, ExternalMCPCall
        self.client.force_login(self.owner)
        response = self.client.post(self.url, {"action": "issue", "name": "Existing",
            "days": "unlimited", "tools": ["read_cash_transactions"],
            "api_url": "https://agent.example.com/v1", "api_token": "fixture-token"}, secure=True)
        token = response.context["new_token"]
        grant = ExternalMCPGrant.objects.get()
        initial = (grant.pk, grant.digest, grant.expires_at, grant.created_at, grant.name)
        connection = ExternalAgentConnection.objects.get(grant=grant)
        call = ExternalMCPCall.objects.create(grant=grant, tool="read_cash_transactions", arguments="{}", result="{}", status=200, duration_ms=5)
        self.assertContains(response, f'id="integration-{grant.pk}" open')
        self.assertContains(response, token)
        page = self.client.get(self.url, secure=True)
        self.assertContains(page, f'id="integration-{grant.pk}"')
        self.assertNotContains(page, f'id="integration-{grant.pk}" open')
        self.assertContains(page, 'value="read_cash_transactions" checked')
        self.assertContains(page, "Сохранить разрешения")
        self.assertNotContains(page, token)
        all_tools = [name for name, _ in read_options(self.owner)]
        payload = {"action": "permissions", "grant_id": grant.pk, "tools": all_tools}
        updated = self.client.post(self.url, payload, secure=True)
        self.assertRedirects(updated, f"/assistant/settings/?section=integrations&integration={grant.pk}#integration-{grant.pk}", fetch_redirect_response=False)
        grant.refresh_from_db()
        self.assertEqual(initial, (grant.pk, grant.digest, grant.expires_at, grant.created_at, grant.name))
        self.assertEqual(_grant("Bearer " + token)[2], set(all_tools) | {"describe_read"})
        self.assertEqual(ExternalMCPGrant.objects.count(), 1)
        self.assertTrue(ExternalAgentConnection.objects.filter(pk=connection.pk, grant=grant).exists())
        self.assertTrue(ExternalMCPCall.objects.filter(pk=call.pk, grant=grant).exists())
        for invalid in ([], ["action_unregistered_example"], ["*"]):
            response = self.client.post(self.url, {**payload, "tools": invalid}, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, f'id="integration-{grant.pk}" open')
            grant.refresh_from_db()
            self.assertEqual(set(grant.tools), set(all_tools))
        other = get_user_model().objects.create_superuser("mcp-other", password="test")
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url, payload, secure=True).status_code, 403)
        self.client.force_login(self.owner)
        self.client.post(self.url, {"action": "revoke", "grant_id": grant.pk}, secure=True)
        self.assertEqual(self.client.post(self.url, payload, secure=True).status_code, 403)
        self.assertIsNone(_grant("Bearer " + token))

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_pilot_actions_are_explicit_opt_in(self, enabled):
        self.client.force_login(self.owner)
        from core.mcp_access import PILOT_CALCULATE, PILOT_CASH_CREATE
        response = self.client.post(self.url, {"action": "issue", "name": "Pilot",
            "days": "1", "tools": ["read_cash_transactions", PILOT_CALCULATE, PILOT_CASH_CREATE]}, secure=True)
        token = response.context["new_token"]
        grant = ExternalMCPGrant.objects.get()
        self.assertEqual(_grant("Bearer " + token)[2], {"read_cash_transactions", "describe_read",
            PILOT_CALCULATE, PILOT_CASH_CREATE, "action_status"})
        self.assertContains(response, 'value="action_cash_transaction_create" checked')
        self.client.post(self.url, {"action": "permissions", "grant_id": grant.pk,
            "tools": ["read_cash_transactions"]}, secure=True)
        self.assertEqual(_grant("Bearer " + token)[2], {"read_cash_transactions", "describe_read"})

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_grouped_permissions_are_disjoint_and_preserve_existing_partial_grant(self, enabled):
        from core.mcp_access import permission_rows, read_options, action_options, PILOT_CALCULATE, PILOT_CASH_CREATE
        self.client.force_login(self.owner)
        selected = ["read_cash_transactions", "read_finance_payroll_lines"]
        rows = permission_rows(self.owner, selected)
        all_tools = [tool["name"] for row in rows for cell in row["cells"] for tool in cell["tools"]]
        self.assertEqual(len(all_tools), len(set(all_tools)))
        self.assertEqual(set(all_tools), set(dict(read_options(self.owner) + action_options(self.owner))))
        by_id = {row["id"]: row for row in rows}
        def names(section, kind):
            return {tool["name"] for cell in by_id[section]["cells"] if cell["kind"] == kind for tool in cell["tools"]}
        self.assertIn(PILOT_CALCULATE, names("calculator", "read"))
        self.assertNotIn(PILOT_CALCULATE, names("calculator", "write"))
        self.assertIn(PILOT_CASH_CREATE, names("cash", "write"))
        self.assertIn("action_cash_transaction_delete", names("cash", "write"))
        self.assertIn("action_workboard_task_create", names("workboards", "write"))
        self.assertNotIn("read_finance_payroll_lines", names("finance", "read"))
        self.assertNotIn("read_finance_payroll_lines", names("payroll", "read"))
        self.assertIn("read_finance_payroll_lines", names("shared:finance+payroll", "read"))
        self.assertTrue(by_id["cash"]["cells"][0]["partial"])
        self.assertEqual({tool["name"] for row in rows for cell in row["cells"] for tool in cell["tools"] if tool["checked"]}, set(selected))
        response = self.client.post(self.url, {"action": "issue", "name": "Partial", "days": "1", "tools": selected}, secure=True)
        grant = ExternalMCPGrant.objects.get()
        token = response.context["new_token"]
        self.assertContains(response, 'data-mcp-permissions')
        self.assertContains(response, 'data-mcp-section="shared:finance+payroll"')
        self.assertContains(response, 'aria-checked="mixed"')
        self.assertContains(response, 'value="read_finance_payroll_lines" checked')
        self.assertContains(response, 'value="read_cash_transactions" checked')
        self.assertNotContains(response, 'value="action_cash_transaction_create" checked')
        self.client.post(self.url, {"action": "permissions", "grant_id": grant.pk, "tools": selected}, secure=True)
        self.assertEqual(_grant("Bearer " + token)[2], set(selected) | {"describe_read"})

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_all_registered_actions_selectable_without_auto_grant(self, enabled):
        from core.mcp_access import issue_grant, read_options, action_options, update_permissions, permission_rows
        from tenders.business_registry import published_business_actions, tool_name
        token = issue_grant(self.owner, "Existing", ["read_cash_transactions"], None)
        grant = ExternalMCPGrant.objects.get()
        expected = {tool_name("action:" + t["id"]) for t in published_business_actions(self.owner)}
        self.assertEqual(set(dict(action_options(self.owner))), expected)
        self.assertEqual(_grant("Bearer " + token)[2], {"read_cash_transactions", "describe_read"})
        rows = permission_rows(self.owner)
        all_tools = [tool["name"] for row in rows for cell in row["cells"] for tool in cell["tools"]]
        self.assertEqual(len(all_tools), len(set(all_tools)))
        self.assertLessEqual(len(all_tools), 128)
        update_permissions(self.owner, grant.pk, all_tools)
        self.assertEqual(_grant("Bearer " + token)[2], set(all_tools) | {"describe_read", "action_status"})
        self.assertNotIn("confirm_action", _grant("Bearer " + token)[2])
