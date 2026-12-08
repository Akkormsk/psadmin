"""No real network, no external credentials, no model calls."""
import hashlib
import json
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.http import HttpResponse

from .external_mcp import ExternalMCPMiddleware, HOST, PATH, _grant
from tenders.mcp_bridge import model_read_payload


@override_settings(ALLOWED_HOSTS=[HOST])
class ExternalMCPTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser("external-test", "test@example.test", "fixture")
        self.token = "A" * 48
        self.digest = hashlib.sha256(self.token.encode()).hexdigest()
        self.config = {"owner_id": self.actor.pk, "expires_at": int(time.time()) + 600,
                       "tools": ["read_cash_transactions"]}
        self.middleware = ExternalMCPMiddleware(lambda request: HttpResponse(status=404))

    def request(self, method, params, token=None, secure=True):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        headers = {"HTTP_HOST": HOST, "HTTP_ACCEPT": "application/json, text/event-stream",
                   "HTTP_MCP_PROTOCOL_VERSION": "2025-03-26"}
        if token is not None:
            headers["HTTP_AUTHORIZATION"] = "Bearer " + token
        return self.middleware(RequestFactory().post(PATH, body, content_type="application/json",
                                                     secure=secure, **headers))

    def test_gate_and_catalogue(self):
        env = {"PSADMIN_EXTERNAL_MCP_GRANTS": json.dumps({self.digest: self.config})}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(self.request("tools/list", {}, self.token).status_code, 404)
            with patch("mysite.external_mcp._enabled", return_value=True):
                self.assertEqual(self.request("tools/list", {}).status_code, 401)
                self.assertEqual(self.request("tools/list", {}, "B"*48).status_code, 401)
                self.assertEqual(self.request("tools/list", {}, self.token, secure=False).status_code, 404)
                response = self.request("tools/list", {}, self.token)
                self.assertEqual(response.status_code, 200, response.content)
                names = {item["name"] for item in json.loads(response.content)["result"]["tools"]}
                self.assertEqual(names, {"read_cash_transactions", "describe_read"})
                rejected = self.request("tools/call", {"name": "action_cash_transaction_create",
                                                        "arguments": {}}, self.token)
                payload = json.loads(rejected.content)
                self.assertTrue("error" in payload or payload["result"].get("isError"), payload)
                self.actor.is_active = False
                self.actor.save(update_fields=["is_active"])
                self.assertEqual(self.request("tools/list", {}, self.token).status_code, 403)

    def test_expired_revoked_and_write_grant_rejected(self):
        for config in ({**self.config, "expires_at": 1},
                       {**self.config, "tools": ["action_cash_transaction_create"]}):
            with patch.dict("os.environ", {"PSADMIN_EXTERNAL_MCP_GRANTS":
                                           json.dumps({self.digest: config})}, clear=True):
                self.assertIsNone(_grant("Bearer " + self.token))
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(_grant("Bearer " + self.token))

    def test_compact_presentation_preserves_raw_values(self):
        result = model_read_payload({"records": [{"id": 1, "account": "card", "amount": "10.00"}],
            "display": {"fields": [{"name": "account", "label": "Счёт"}],
                        "records": [{"id": 1, "account": "Карта", "amount": "10.00"}]}})
        self.assertEqual(result["records"][0]["account"], "card")
        self.assertEqual(result["field_labels"], {"account": "Счёт"})
        self.assertEqual(result["display_values"], [{"account": "Карта"}])
        self.assertNotIn("display", result)
