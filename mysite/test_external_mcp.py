"""No real network, no external credentials, no model calls."""
import hashlib
import json
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.http import HttpResponse

from .external_mcp import ExternalMCPMiddleware, HOST, PROD_HOST, PATH, _grant, _enabled, public_host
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

    def request(self, method, params, token=None, secure=True, host=HOST):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        headers = {"HTTP_HOST": host, "HTTP_ACCEPT": "application/json, text/event-stream",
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

    @override_settings(ALLOWED_HOSTS=[HOST, PROD_HOST])
    def test_production_gate_requires_own_managed_bearer_and_exact_host(self):
        from types import SimpleNamespace
        from core.mcp_access import issue_grant
        from tenders.agent_mode import switching_enabled
        env = {"PSADMIN_EXTERNAL_MCP_ENABLED": "1",
               "PSADMIN_EXTERNAL_MCP_ENVIRONMENT": "production",
               "PSADMIN_LOCAL_HERMES_RETIRED": "1",
               "PSADMIN_EXTERNAL_MCP_GRANTS": json.dumps({self.digest: self.config})}
        with patch.dict("os.environ", env, clear=True):
            with patch("mysite.external_mcp.settings", SimpleNamespace(DATABASES={"default": {"HOST": "test-db"}})):
                self.assertFalse(_enabled())
            with patch("mysite.external_mcp.settings", SimpleNamespace(DATABASES={"default": {"HOST": "db"}})):
                self.assertTrue(_enabled())
                self.assertTrue(switching_enabled())
                self.assertEqual(public_host(), PROD_HOST)
                self.assertIsNone(_grant("Bearer " + self.token))
                self.assertEqual(self.request("tools/list", {}, self.token, host=PROD_HOST).status_code, 401)
                token = issue_grant(self.actor, "Production", ["read_cash_transactions"], None)
                self.assertEqual(self.request("tools/list", {}, token, host=HOST).status_code, 404)
                self.assertEqual(self.request("tools/list", {}, token, host=PROD_HOST, secure=False).status_code, 404)
                response = self.request("tools/list", {}, token, host=PROD_HOST)
                self.assertEqual(response.status_code, 200, response.content)
                names = {item["name"] for item in json.loads(response.content)["result"]["tools"]}
                self.assertEqual(names, {"read_cash_transactions", "describe_read"})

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


    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_calculator_catalogue_contract_and_real_catalog_rows(self, enabled):
        from decimal import Decimal
        from calculator.models import Estimate, PriceItem, CalculatorSettings
        from core.mcp_access import issue_grant, PILOT_CALCULATE
        from calculator.actions import calculate_estimate

        CalculatorSettings.objects.update_or_create(pk=1, defaults={"hourly_rate": Decimal("550")})
        paper = PriceItem.objects.create(category="paper", name="Synthetic SRA3",
                                        unit_name="лист", unit_price=Decimal("12"))
        printing = PriceItem.objects.create(category="xerox", name="Synthetic duplex side",
                                            unit_name="отпечаток", unit_price=Decimal("10"))
        token = issue_grant(self.actor, "Calculation", [PILOT_CALCULATE, "read_calculator_price_items"], None)
        response = self.request("tools/list", {}, token)
        self.assertEqual(response.status_code, 200, response.content)
        entry = next(t for t in json.loads(response.content)["result"]["tools"] if t["name"] == PILOT_CALCULATE)
        schema = entry["inputSchema"]
        self.assertEqual(set(schema["required"]), {"product_quantity", "lines"})
        self.assertIn("psadmin_turn_ref", schema["properties"])
        self.assertNotIn("psadmin_turn_ref", schema["required"])
        line = schema["properties"]["lines"]["items"]
        self.assertEqual(line["type"], "object")
        self.assertEqual(set(line["required"]), {"category", "quantity"})
        self.assertIn("item_id", line["properties"])
        self.assertIn("paper", line["properties"]["category"]["enum"])
        self.assertIn("read_calculator_price_items", entry["description"])
        read = self.request("tools/call", {"name": "read_calculator_price_items", "arguments": {
            "plan": {"fields": ["id", "category", "name", "unit_name"], "filters": [
                {"field": "id", "op": "in", "value": [paper.pk, printing.pk]}], "limit": 2}}}, token)
        self.assertEqual(read.status_code, 200, read.content)
        data = json.loads(read.content)["result"]
        self.assertFalse(data.get("isError"), data)
        self.assertEqual({row["id"] for row in data["structuredContent"]["records"]}, {paper.pk, printing.pk})
        args = {"calculator_type": "sheet", "product_quantity": 100, "work_hours": 1,
                "lines": [{"category": "paper", "item_id": paper.pk, "quantity": 5},
                          {"category": "xerox", "item_id": printing.pk, "quantity": 10}]}
        response = self.request("tools/call", {"name": PILOT_CALCULATE, "arguments": args}, token)
        self.assertEqual(response.status_code, 200, response.content)
        result = json.loads(response.content)["result"]
        self.assertFalse(result.get("isError"), result)
        summary = result["structuredContent"]["summary"]
        self.assertEqual(summary, {k: str(v) for k, v in calculate_estimate(args)[-1].items()})
        self.assertEqual(Decimal(summary["material_cost"]), Decimal("160"))
        self.assertEqual(Decimal(summary["cost_price"]), Decimal("710"))
        self.assertEqual(Decimal(summary["setup_fee"]), Decimal("500"))
        self.assertEqual(Decimal(summary["standard"]), Decimal("1645"))
        self.assertFalse(Estimate.objects.exists())

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_existing_bearer_uses_edited_catalogue_on_next_request(self, enabled):
        from core.mcp_access import issue_grant, update_permissions, read_options
        token = issue_grant(self.actor, "Editable", ["read_cash_transactions"], None)
        def names():
            reply = self.request("tools/list", {}, token)
            self.assertEqual(reply.status_code, 200, reply.content)
            return {entry["name"] for entry in json.loads(reply.content)["result"]["tools"]}
        self.assertEqual(names(), {"read_cash_transactions", "describe_read"})
        from core.models import ExternalMCPGrant
        grant = ExternalMCPGrant.objects.get(owner=self.actor)
        all_tools = {name for name, _ in read_options(self.actor)}
        update_permissions(self.actor, grant.pk, list(all_tools))
        self.assertEqual(names(), all_tools | {"describe_read"})
        self.assertIn("read_tender_selection_tenders", names())
        tender = self.request("tools/call", {"name": "read_tender_selection_tenders",
            "arguments": {"plan": {"fields": ["id"], "limit": 10}}}, token)
        self.assertEqual(tender.status_code, 200)
        payload = json.loads(tender.content)
        self.assertNotIn("error", payload)
        self.assertFalse(payload["result"].get("isError"), payload)
        alternative = next(name for name in sorted(all_tools) if name != "read_cash_transactions")
        update_permissions(self.actor, grant.pk, [alternative])
        self.assertEqual(names(), {alternative, "describe_read"})
        denied = self.request("tools/call", {"name": "read_cash_transactions", "arguments": {"plan": {"fields": ["id"], "limit": 1}}}, token)
        payload = json.loads(denied.content)
        self.assertTrue("error" in payload or payload["result"].get("isError"), payload)


    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_external_incoming_latest_ten_real_records(self, enabled):
        """Exact owner scenario over real synthetic rows, without model calls."""
        from datetime import timedelta
        from decimal import Decimal
        from django.utils import timezone
        from core.mcp_access import issue_grant
        from core.models import ExternalMCPGrant
        from tender_selection.models import Tender
        now = timezone.now()
        rows = []
        for i in range(12):
            rows.append(Tender.objects.create(
                purchase_number=f"0000000000000000{i:03d}",
                title=f"Synthetic incoming {i}",
                max_price=Decimal("999999") if i == 11 else Decimal(1000 + i * 100),
                first_seen_at=now - timedelta(hours=i),
                collecting_finished_at=now + timedelta(days=1),
            ))
        Tender.objects.create(purchase_number="0000000000000000999",
            title="Expired", first_seen_at=now + timedelta(minutes=1),
            collecting_finished_at=now - timedelta(days=1), max_price=Decimal("9999999"))
        Tender.objects.create(purchase_number="0000000000000000998",
            title="Dismissed", first_seen_at=now + timedelta(minutes=1),
            collecting_finished_at=now + timedelta(days=1), status=Tender.DISMISSED,
            max_price=Decimal("9999999"))
        tool = "read_tender_selection_tenders"
        token = issue_grant(self.actor, "Incoming READ acceptance", [tool], None)
        catalogue = json.loads(self.request("tools/list", {}, token).content)
        self.assertEqual({entry["name"] for entry in catalogue["result"]["tools"]}, {tool, "describe_read"})
        for name, args in (
            ("describe_read", {"resource": tool}),
            (tool, {"plan": {"fields": ["id"], "limit": 1}}),
            (tool, {"plan": {"view": "incoming", "fields": ["id", "title", "purchase_number",
                "max_price", "first_seen_at"], "order_by": ["-first_seen_at"], "limit": 10}}),
        ):
            response = self.request("tools/call", {"name": name, "arguments": args}, token)
            self.assertEqual(response.status_code, 200, response.content)
            payload = json.loads(response.content)
            self.assertNotIn("error", payload)
            self.assertFalse(payload["result"].get("isError"), payload)
        result = payload["result"]["structuredContent"]
        self.assertEqual(result["total_count"], 12)
        self.assertEqual([row["id"] for row in result["records"]], [row.pk for row in rows[:10]])
        best = max(result["records"], key=lambda row: Decimal(str(row["max_price"])))
        self.assertEqual(best["id"], rows[9].pk)
        grant = ExternalMCPGrant.objects.get(owner=self.actor)
        self.assertEqual(list(grant.calls.order_by("pk").values_list("tool", flat=True)),
                         ["describe_read", tool, tool])

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_managed_action_pilot_requires_bound_turn_and_owner_confirmation(self, enabled):
        from core.mcp_access import issue_grant, update_permissions, PILOT_CALCULATE, PILOT_CASH_CREATE
        from core.models import ExternalMCPGrant
        from cash.models import CashTransaction
        from calculator.models import Estimate
        from tenders.external_action_pilot import new_turn_ref, turn_digest, REF_FIELD
        from tenders.agent_mode import create_with_mode
        from django.urls import reverse
        from django.utils import timezone
        token = issue_grant(self.actor, "Pilot", ["read_cash_transactions", PILOT_CALCULATE, PILOT_CASH_CREATE],
                            None, api_url="https://agent.example.com/v1", api_token="fixture")
        grant = ExternalMCPGrant.objects.get(owner=self.actor)
        self.client.force_login(self.actor)
        def call(name, args):
            response = self.request("tools/call", {"name": name, "arguments": args}, token)
            self.assertEqual(response.status_code, 200, response.content)
            return json.loads(response.content)
        def ok(name, args):
            payload = call(name, args)
            self.assertNotIn("error", payload)
            self.assertFalse(payload["result"].get("isError"), payload)
            return payload["result"]["structuredContent"]
        def denied(name, args):
            payload = call(name, args)
            self.assertTrue("error" in payload or payload["result"].get("isError"), payload)
        catalogue = json.loads(self.request("tools/list", {}, token).content)
        self.assertEqual({entry["name"] for entry in catalogue["result"]["tools"]},
            {"read_cash_transactions", "describe_read", PILOT_CALCULATE, PILOT_CASH_CREATE, "action_status"})
        self.assertIn("summary", ok(PILOT_CALCULATE, {"product_quantity": 100, "lines": []}))
        self.assertFalse(Estimate.objects.exists())
        args = {"operation_date": "2026-12-09", "account": "cash", "direction": "expense",
                "amount": 100, "reason": "synthetic"}
        denied(PILOT_CASH_CREATE, args)
        ref = new_turn_ref()
        denied(PILOT_CASH_CREATE, {**args, REF_FIELD: ref})
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1", "PSADMIN_LOCAL_HERMES_RETIRED": "1"}):
            chat = create_with_mode(self.actor, "", {}, f"external:{grant.pk}")
            chat.context.update(external_turn="running", external_turn_ref_digest=turn_digest(ref),
                                external_turn_started_at=timezone.now().isoformat())
            chat.save(update_fields=["context"])
            bound = {**args, REF_FIELD: ref}
            denied(PILOT_CASH_CREATE, {**args, REF_FIELD: new_turn_ref()})
            proposal = ok(PILOT_CASH_CREATE, bound)
            request_id = proposal["request_id"]
            self.assertEqual(proposal["status"], "waiting_confirmation")
            self.assertEqual(ok(PILOT_CASH_CREATE, bound)["request_id"], request_id)
            self.assertFalse(CashTransaction.objects.exists())
            denied("confirm_action", {"request_id": request_id})
            denied("action_cash_transaction_delete", {"transaction_id": 1})
            url = reverse("assistant_conversation_action_confirm", args=[chat.pk, request_id])
            self.assertEqual(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).status_code, 409)
            chat.context["external_turn"] = "done"
            chat.save(update_fields=["context"])
            denied(PILOT_CASH_CREATE, bound)
            other = get_user_model().objects.create_superuser("foreign-pilot", password="fixture")
            self.client.force_login(other)
            self.assertEqual(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).status_code, 404)
            self.client.force_login(self.actor)
            self.assertEqual(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).status_code, 200)
            self.assertEqual(CashTransaction.objects.count(), 1)
            self.assertTrue(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).json()["replayed"])
            self.assertEqual(CashTransaction.objects.count(), 1)
            ref2 = new_turn_ref()
            chat.context.update(external_turn="running", external_turn_ref_digest=turn_digest(ref2),
                                external_turn_started_at=timezone.now().isoformat())
            chat.save(update_fields=["context"])
            self.assertEqual(ok("action_status", {"request_id": request_id, REF_FIELD: ref2})["status"], "completed")
            second = ok(PILOT_CASH_CREATE, {**args, "reason": "cancel", REF_FIELD: ref2})["request_id"]
            chat.context["external_turn"] = "done"
            chat.save(update_fields=["context"])
            url2 = reverse("assistant_conversation_action_confirm", args=[chat.pk, second])
            self.assertEqual(self.client.post(url2, {"accept": "no"}, secure=True, HTTP_HOST=HOST).json()["receipt"]["status"], "cancelled")
            self.assertEqual(CashTransaction.objects.count(), 1)
            ref3 = new_turn_ref()
            chat.context.update(external_turn="running", external_turn_ref_digest=turn_digest(ref3),
                                external_turn_started_at=timezone.now().isoformat())
            chat.save(update_fields=["context"])
            third = ok(PILOT_CASH_CREATE, {**args, "reason": "revoked", REF_FIELD: ref3})["request_id"]
            chat.context["external_turn"] = "done"
            chat.save(update_fields=["context"])
            update_permissions(self.actor, grant.pk, ["read_cash_transactions"])
            url3 = reverse("assistant_conversation_action_confirm", args=[chat.pk, third])
            self.assertEqual(self.client.post(url3, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).status_code, 409)
            self.assertEqual(CashTransaction.objects.count(), 1)
            denied(PILOT_CASH_CREATE, {**args, REF_FIELD: ref3})
        self.assertFalse(grant.calls.filter(arguments__contains=ref).exists())

    @patch("mysite.external_mcp._enabled", return_value=True)
    def test_all_actions_catalogue_and_exact_permission_for_workboard_confirmation(self, enabled):
        from core.mcp_access import issue_grant, update_permissions, read_options, action_options, external_action_catalogue
        from core.models import ExternalMCPGrant
        from tenders.models import WorkBoard
        from tenders.external_action_pilot import new_turn_ref, turn_digest, REF_FIELD
        from tenders.agent_mode import create_with_mode
        from django.urls import reverse
        from django.utils import timezone
        from jsonschema import Draft202012Validator
        all_tools = list(dict(read_options(self.actor) + action_options(self.actor)))
        token = issue_grant(self.actor, "All", all_tools, None,
                            api_url="https://agent.example.com/v1", api_token="fixture")
        grant = ExternalMCPGrant.objects.get(owner=self.actor)
        result = self.request("tools/list", {}, token)
        self.assertEqual(result.status_code, 200, result.content)
        catalogue = json.loads(result.content)["result"]["tools"]
        self.assertEqual({entry["name"] for entry in catalogue}, set(all_tools) | {"describe_read", "action_status"})
        actions = external_action_catalogue(self.actor)
        for entry in catalogue:
            schema = entry["inputSchema"]
            Draft202012Validator.check_schema(schema)
            if entry["name"] in actions:
                self.assertEqual(REF_FIELD in schema.get("required", []), not actions[entry["name"]]["mcp_direct_read"])
        board_action = "action_workboard_create"
        self.client.force_login(self.actor)
        with patch.dict("os.environ", {"PSADMIN_MANUAL_SYNC_UI": "1", "PSADMIN_LOCAL_HERMES_RETIRED": "1"}):
            chat = create_with_mode(self.actor, "", {}, f"external:{grant.pk}")
            def start():
                ref = new_turn_ref()
                chat.context.update(external_turn="running", external_turn_ref_digest=turn_digest(ref),
                                    external_turn_started_at=timezone.now().isoformat())
                chat.save(update_fields=["context"])
                return ref
            def stop():
                chat.context["external_turn"] = "done"
                chat.save(update_fields=["context"])
            def propose(name, ref):
                response = self.request("tools/call", {"name": board_action,
                    "arguments": {"name": name, REF_FIELD: ref}}, token)
                payload = json.loads(response.content)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(payload["result"].get("isError"), payload)
                self.assertEqual(payload["result"]["structuredContent"]["status"], "waiting_confirmation")
                return reverse("assistant_conversation_action_confirm",
                    args=[chat.pk, payload["result"]["structuredContent"]["request_id"]])
            url = propose("Synthetic board", start())
            stop()
            self.assertFalse(WorkBoard.objects.filter(name="Synthetic board").exists())
            update_permissions(self.actor, grant.pk, ["action_cash_transaction_create", "read_cash_transactions"])
            self.assertEqual(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).status_code, 409)
            self.assertFalse(WorkBoard.objects.filter(name="Synthetic board").exists())
            update_permissions(self.actor, grant.pk, [board_action, "read_cash_transactions"])
            url = propose("Synthetic board confirmed", start())
            stop()
            self.assertEqual(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).status_code, 200)
            self.assertEqual(WorkBoard.objects.filter(name="Synthetic board confirmed").count(), 1)
            self.assertTrue(self.client.post(url, {"accept": "yes"}, secure=True, HTTP_HOST=HOST).json()["replayed"])
            self.assertEqual(WorkBoard.objects.filter(name="Synthetic board confirmed").count(), 1)

    def test_tool_switches_filter_managed_bearer_without_expanding_grants(self):
        from core.models import AssistantProfile, ExternalMCPGrant
        from core.mcp_access import effective_tools
        from tenders.external_action_pilot import grant_for_conversation
        from types import SimpleNamespace
        grant = ExternalMCPGrant.objects.create(owner=self.actor, name="Switches", digest=self.digest,
            tools=["read_cash_transactions", "action_cash_transaction_create", "action_calculator_sheet_calculate"])
        profile = AssistantProfile.objects.create(grant=grant, read_enabled=True, write_enabled=False)
        auth = "Bearer " + self.token
        allowed = _grant(auth)[2]
        self.assertIn("read_cash_transactions", allowed)
        self.assertIn("action_calculator_sheet_calculate", allowed)
        self.assertNotIn("action_cash_transaction_create", allowed)
        self.assertNotIn("action_status", allowed)
        conversation = SimpleNamespace(context={"integration_id": grant.pk}, engine_key=f"external:{grant.pk}")
        self.assertIsNone(grant_for_conversation(self.actor, conversation, action_name="action_cash_transaction_create"))
        profile.read_enabled = False
        profile.write_enabled = True
        profile.save()
        allowed = _grant(auth)[2]
        self.assertNotIn("read_cash_transactions", allowed)
        self.assertNotIn("describe_read", allowed)
        self.assertNotIn("action_calculator_sheet_calculate", allowed)
        self.assertIn("action_cash_transaction_create", allowed)
        self.assertIsNotNone(grant_for_conversation(self.actor, conversation, action_name="action_cash_transaction_create"))
        profile.write_enabled = False
        profile.save()
        self.assertEqual(_grant(auth)[2], frozenset())
        self.assertEqual(effective_tools(grant), frozenset())
        self.assertEqual(grant.tools, ["read_cash_transactions", "action_cash_transaction_create", "action_calculator_sheet_calculate"])
