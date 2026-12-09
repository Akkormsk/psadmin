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
        self.url = reverse("data") + "?tab=integrations"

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
            "days": "7", "tools": ["action_cash_transaction_create"]}, secure=True)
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
