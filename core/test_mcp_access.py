import hashlib
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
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
