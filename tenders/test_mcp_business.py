from datetime import timedelta, date
from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import patch
import re
import json

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cash.models import CashTransaction
from tender_selection.models import TenderHistory
from .chat_conversations import create_conversation
from .mcp_bridge import MCPReadBridge, build_mcp_read_server, audit_mcp_catalogue
from .mcp_http import build_mcp_http_app
from .business_registry import (AssistantTool, AssistantResource, available_resources, published_business_actions,
                              register_tool, register_resource, execute_tool, AssistantToolError, public_json_schema, publish_action)
from . import business_registry as assistant_tools


class MCPBusinessTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser("mcp-business", "mcp@example.test", "fixture-password")
        self.conversation = create_conversation(self.actor)
        self.bridge = MCPReadBridge(actor_id=self.actor.pk, scopes={}, all_resources=True,
                                    conversation_id=self.conversation.pk, actions=True)
        self.client.force_login(self.actor)

    def test_catalogue_matches_shared_registry_and_future_registration(self):
        def names():
            return {item["name"] for item in self.bridge.list_tools()}
        expected = {"read_" + re.sub(r"[^A-Za-z0-9_-]", "_", item["id"]) for item in available_resources(self.actor)}
        expected |= {"action_" + re.sub(r"[^A-Za-z0-9_-]", "_", item["id"]) for item in published_business_actions(self.actor)}
        self.assertEqual(names(), expected | {"describe_read", "action_status"})
        self.assertEqual(audit_mcp_catalogue(self.actor), ([], []))
        with patch.dict(assistant_tools._TOOLS), patch.dict(assistant_tools._RESOURCES):
            @publish_action("cash.future_action", "Future action", {"value": "string"}, areas=("cash",))
            def future_action(user, payload):
                """Synthetic new operation declared at the shared executor."""
                return {"value": payload["value"]}
            register_resource(AssistantResource("cash.future_resource", "Future resource", "Synthetic new resource",
                                                "cash.CashTransaction", ("cash",)))
            self.assertIn("action_cash_future_action", names())
            self.assertIn("read_cash_future_resource", names())
            self.assertEqual(audit_mcp_catalogue(self.actor), ([], []))
        self.assertNotIn("action_cash_future_action", names())
        self.assertNotIn("read_cash_future_resource", names())
        with self.assertRaises(ValueError):
            build_mcp_http_app(self.bridge, credential_file="/nonexistent", allowed_hosts=["localhost"])

    def test_native_mcp_does_not_depend_on_legacy_function_builder(self):
        with patch("legacy_agent.tools._function_definition", side_effect=AssertionError("legacy builder")):
            catalogue = {item["name"]: item for item in self.bridge.list_tools()}
            self.assertIn("read_cash_transactions", catalogue)
            self.assertIn("action_cash_transaction_create", catalogue)
            self.assertEqual(audit_mcp_catalogue(self.actor), ([], []))
            self.assertIn("бюджет", catalogue["action_tender_analyze"]["description"])
            self.assertNotIn("После подтверждения:", catalogue["action_cash_transaction_create"]["description"])
            scoped = MCPReadBridge(actor_id=self.actor.pk, scopes={})
            self.assertEqual(scoped.list_tools(), [])

    def test_undeclared_model_call_is_blocked_before_network_and_rolls_back(self):
        from .model_call_policy import ModelCallDenied
        from .services import _ai_gateway_json
        from .models import OwnerFeedbackEvent
        with patch.dict(assistant_tools._TOOLS), patch("tenders.services.urlopen") as network:
            @publish_action("cash.unexpected_model", "Unexpected model", {}, areas=("cash",))
            def unexpected_model(user, payload):
                """Test a forbidden model attempt even if the executor swallows its error."""
                CashTransaction.objects.create(operation_date=date(2026, 12, 7), account="cash",
                    direction="expense", amount=1, reason="rollback", created_by=user)
                try:
                    _ai_gateway_json("must not be sent")
                except ModelCallDenied:
                    pass
                return {"status": "incorrect success"}
            request = self.bridge.call_tool("action_cash_unexpected_model", {})
            url = reverse("assistant_conversation_action_confirm",
                          args=[self.conversation.pk, request["request_id"]])
            self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 409)
            network.assert_not_called()
            self.assertFalse(CashTransaction.objects.exists())
            self.assertFalse(OwnerFeedbackEvent.objects.filter(payload__kind="external_action_receipt").exists())

    def test_normal_schema_preserves_optional_and_open_business_object(self):
        schema = public_json_schema({"required": "integer", "optional": "object?",
                                    "nested": {"type": "object", "properties": {"x": "string?"}}})
        self.assertEqual(schema["required"], ["required", "nested"])
        self.assertEqual(schema["properties"]["nested"]["required"], [])
        self.assertTrue(schema["properties"]["optional"]["anyOf"][0]["additionalProperties"])

    @skipUnless(find_spec("mcp"), "MCP SDK installed in dedicated CI")
    def test_all_published_schemas_are_valid_json_schema(self):
        from jsonschema import Draft202012Validator
        for tool in self.bridge.list_tools():
            with self.subTest(tool=tool["name"]):
                Draft202012Validator.check_schema(tool["input_schema"])

    def test_read_archive_ranks_entire_filtered_set_not_first_fifty(self):
        now = timezone.now()
        rows = []
        for i in range(62):
            rows.append(TenderHistory(purchase_number=f"MCP-{i}", archived_at=now-timedelta(days=2),
                        participation_snapshot={"complete": True, "profit": str(i * 100), "roi": str(i)}))
        rows.extend([
            TenderHistory(purchase_number="MCP-old", archived_at=now-timedelta(days=40),
                          participation_snapshot={"complete": True, "profit": "99999"}),
            TenderHistory(purchase_number="MCP-incomplete", archived_at=now-timedelta(days=2),
                          participation_snapshot={"complete": False, "profit": "99999"}),
            TenderHistory(purchase_number="MCP-unknown", archived_at=now-timedelta(days=2),
                          participation_snapshot={"complete": True, "profit": None}),
        ])
        TenderHistory.objects.bulk_create(rows)
        plan = {"fields": ["purchase_number", "planned_profit", "planned_roi"],
                "filters": [{"field": "archived_at", "op": "gte", "value": (now-timedelta(days=30)).isoformat()},
                            {"field": "planned_profit", "op": "isnull", "value": False}],
                "order_by": "-planned_profit", "limit": 3,
                "aggregates": [{"field": "planned_profit", "op": "sum"}]}
        result = self.bridge.call_tool("read_tender_selection_tender_history", {"plan": plan})
        self.assertEqual(result["total_count"], 62)
        self.assertEqual([r["purchase_number"] for r in result["records"]], ["MCP-61", "MCP-60", "MCP-59"])
        self.assertEqual(float(result["aggregates"]["sum_planned_profit"]), 189100)
        shared = execute_tool("read", self.actor, {"plan": {**plan, "entity": "tender_selection.TenderHistory"}})
        self.assertEqual(result, shared)
        details = self.bridge.call_tool("describe_read", {"resource": "read_tender_selection_tender_history"})
        self.assertIn("planned_profit", [field["name"] for field in details["metadata"]["fields"]])

    @skipUnless(find_spec("mcp"), "MCP SDK installed in dedicated CI")
    def test_direct_read_discovery_compact_metadata_and_recoverable_error(self):
        from mcp import Client
        TenderHistory.objects.create(purchase_number="MCP-labels", archived_at=timezone.now(),
                                     participation_snapshot={"complete": True, "profit": "100"})
        async def exercise():
            async with Client(build_mcp_read_server(self.bridge)) as client:
                catalogue = await client.list_tools()
                tool = next(t for t in catalogue.tools if t.name == "read_tender_selection_tender_history")
                fields = tool.input_schema["properties"]["plan"]["properties"]["fields"]["description"]
                self.assertIn("purchase_number — Номер закупки", fields)
                self.assertIn("planned_profit", fields)
                cash = next(t for t in catalogue.tools if t.name == "read_cash_transactions")
                cash_fields = cash.input_schema["properties"]["plan"]["properties"]["fields"]["description"]
                self.assertIn("card = Карта", cash_fields)
                self.assertIn("income = Приход", cash_fields)
                details = await client.call_tool("describe_read", {"resource": tool.name})
                self.assertFalse(details.is_error)
                self.assertLess(len(json.dumps(details.structured_content, ensure_ascii=False).encode()), 20000)
                self.assertNotIn("schema", details.structured_content)
                self.assertIn("purchase_number", [f["name"] for f in details.structured_content["metadata"]["fields"]])
                rejected = await client.call_tool(tool.name, {"plan": {"fields": ["number"]}})
                self.assertTrue(rejected.is_error)
                self.assertIn("Недоступное поле", rejected.content[0].text)
                result = await client.call_tool(tool.name, {"plan": {"fields": ["purchase_number", "planned_profit"]}})
                self.assertFalse(result.is_error)
                self.assertNotIn("display", result.structured_content)
                self.assertIn("purchase_number", result.structured_content["field_labels"])
        async_to_sync(exercise)()

    @skipUnless(find_spec("mcp"), "MCP SDK installed in dedicated CI")
    def test_external_action_preview_and_existing_web_confirmation(self):
        from mcp import Client
        args = {"operation_date": "2026-12-07", "account": "cash", "direction": "expense",
                "amount": 200, "reason": "synthetic"}
        async def exercise():
            async with Client(build_mcp_read_server(self.bridge)) as client:
                result = await client.call_tool("action_cash_transaction_create", args)
                self.assertFalse(result.is_error, result.content)
                self.assertEqual(result.structured_content["status"], "waiting_confirmation")
                return result.structured_content["request_id"]
        request_id = async_to_sync(exercise)()
        self.assertEqual(CashTransaction.objects.count(), 0)
        self.assertEqual(self.bridge.call_tool("action_cash_transaction_create", args)["request_id"], request_id)
        with self.assertRaises(AssistantToolError):
            self.bridge.call_tool("confirm_action", {"request_id": request_id})
        url = reverse("assistant_conversation_action_confirm", args=[self.conversation.pk, request_id])
        self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
        self.assertEqual(CashTransaction.objects.count(), 1)
        self.assertEqual(float(CashTransaction.objects.get().amount), 200)
        self.assertTrue(self.client.post(url, {"accept": "yes"}).json()["replayed"])
        self.assertEqual(CashTransaction.objects.count(), 1)
        self.assertEqual(self.bridge.call_tool("action_status", {"request_id": request_id})["status"], "completed")

    @skipUnless(find_spec("mcp"), "MCP SDK installed in dedicated CI")
    def test_stale_and_foreign_confirmation_rejected(self):
        row = CashTransaction.objects.create(operation_date=date(2026, 12, 7), account="cash",
                    direction="expense", amount=100, reason="synthetic", created_by=self.actor)
        request = self.bridge.call_tool("action_cash_transaction_delete", {"transaction_id": row.pk})
        url = reverse("assistant_conversation_action_confirm", args=[self.conversation.pk, request["request_id"]])
        other = get_user_model().objects.create_superuser("other-mcp", "other@example.test", "fixture-password")
        self.client.force_login(other)
        self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 404)
        self.client.force_login(self.actor)
        row.amount = 200
        row.save(update_fields=["amount"])
        self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 409)
        self.assertTrue(CashTransaction.objects.filter(pk=row.pk).exists())

    @skipUnless(find_spec("mcp"), "MCP SDK installed in dedicated CI")
    def test_order_actions_use_existing_services(self):
        from orders.models import OrderEstimate, OrderPreferences
        from .models import WorkBoardCard
        from .workboards import create_board

        def confirm(name, args):
            request = self.bridge.call_tool(name, args)
            self.assertEqual(request["status"], "waiting_confirmation")
            response = self.client.post(reverse("assistant_conversation_action_confirm",
                                      args=[self.conversation.pk, request["request_id"]]), {"accept": "yes"})
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()["receipt"]["result"]

        payload = {"name": "Synthetic order", "coefficient": "2", "vat": "5",
                   "delivery": "10", "extra_expenses": "5", "lines": [
                       {"name": "Synthetic product", "quantity": "2", "unit_cost": "50",
                        "sale_unit": None, "manual": False}]}
        created = confirm("action_orders_create", payload)
        estimate = OrderEstimate.objects.get(pk=created["estimate_id"])
        self.assertEqual(estimate.summary_snapshot["sale_total"], "200.00")
        payload["name"] = "Changed order"
        payload["lines"][0]["id"] = estimate.lines.get().pk
        confirm("action_orders_update", {**payload, "estimate_id": estimate.pk, "revision": created["revision"]})
        estimate.refresh_from_db()
        self.assertEqual(estimate.name, "Changed order")
        copy = confirm("action_orders_duplicate", {"estimate_id": estimate.pk})
        self.assertNotEqual(copy["estimate_id"], estimate.pk)
        confirm("action_orders_delete", {"estimate_id": copy["estimate_id"]})
        self.assertFalse(OrderEstimate.objects.filter(pk=copy["estimate_id"]).exists())
        board = create_board(self.actor, "Synthetic destination")
        confirm("action_orders_set_default_board", {"board_id": board.pk})
        self.assertEqual(OrderPreferences.objects.get(user=self.actor).default_board_id, board.pk)
        transferred = confirm("action_orders_send_to_board", {"estimate_id": estimate.pk})
        self.assertTrue(WorkBoardCard.objects.filter(pk=transferred["card_id"], board=board).exists())

    @skipUnless(find_spec("mcp"), "MCP SDK installed in dedicated CI")
    def test_external_action_expiry_and_read_complexity_limits(self):
        from .models import OwnerFeedbackEvent
        args = {"operation_date": "2026-12-07", "account": "cash", "direction": "expense",
                "amount": 100, "reason": "Synthetic expired proposal"}
        proposal = self.bridge.call_tool("action_cash_transaction_create", args)
        request_id = proposal["request_id"]
        OwnerFeedbackEvent.objects.filter(pk=request_id).update(created_at=timezone.now()-timedelta(hours=1))
        self.assertEqual(self.bridge.call_tool("action_status", {"request_id": request_id})["status"], "expired")
        url = reverse("assistant_conversation_action_confirm", args=[self.conversation.pk, request_id])
        self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 409)
        self.assertEqual(CashTransaction.objects.count(), 0)
        with self.assertRaises(AssistantToolError):
            self.bridge.call_tool("read_cash_transactions", {"plan": {"fields": ["amount"] * 33}})
        with self.assertRaises(AssistantToolError):
            self.bridge.call_tool("read_cash_transactions", {"plan": {
                "fields": ["amount"], "group_by": [{"field": "operation_date", "period": "day"}],
                "filters": [{"field": "operation_date", "op": "gte", "value": "2026-01-01"},
                            {"field": "operation_date", "op": "lte", "value": "2026-12-07"}],
                "aggregates": [{"field": "amount", "op": "sum"}]}})

    def test_verified_calculators_return_results_without_confirmation_or_writes(self):
        from calculator.models import CalculatorSettings, Estimate
        from orders.models import OrderEstimate
        from .models import OwnerFeedbackEvent
        CalculatorSettings.objects.all().delete()
        result = self.bridge.call_tool("action_calculator_sheet_calculate", {"product_quantity": 100, "lines": []})
        self.assertIn("summary", result)
        self.assertFalse(CalculatorSettings.objects.exists())
        self.assertFalse(Estimate.objects.exists())
        payload = {"coefficient": "2", "vat": "5", "delivery": "10", "extra_expenses": "5", "lines": [
            {"name": "Test", "quantity": "2", "unit_cost": "50", "sale_unit": None, "manual": False}]}
        result = self.bridge.call_tool("action_orders_calculate", payload)
        self.assertEqual(result["summary"]["sale_total"], "200.00")
        self.assertFalse(OrderEstimate.objects.exists())
        self.assertFalse(OwnerFeedbackEvent.objects.exists())

    def test_final_text_does_not_supersede_confirmation_and_clear_preserves_receipt(self):
        from .chat_conversations import add_assistant_message, clear_conversations
        from .models import OwnerFeedbackEvent
        args = {"operation_date": "2026-12-07", "account": "cash", "direction": "expense",
                "amount": 100, "reason": "synthetic"}
        request = self.bridge.call_tool("action_cash_transaction_create", args)
        add_assistant_message(self.conversation, "Подготовил предложение.")
        self.assertEqual(self.bridge.call_tool("action_status", {"request_id": request["request_id"]})["status"],
                         "waiting_confirmation")
        self.assertEqual(self.bridge.call_tool("action_cash_transaction_create", args)["request_id"],
                         request["request_id"])
        url = reverse("assistant_conversation_action_confirm", args=[self.conversation.pk, request["request_id"]])
        self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
        self.assertEqual(clear_conversations(self.actor), 1)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.status, "archived")
        self.assertTrue(OwnerFeedbackEvent.objects.filter(interaction=self.conversation,
                        payload__kind="external_action_receipt").exists())
        self.assertEqual(CashTransaction.objects.count(), 1)

    def test_host_tool_grant_restricts_discovery_execution_and_metadata(self):
        requested = ["read_cash_transactions", "describe_read"]
        bridge = MCPReadBridge(actor_id=self.actor.pk, scopes={}, all_resources=True,
            conversation_id=self.conversation.pk, actions=True, allowed_tools=requested)
        requested.append("action_cash_transaction_create")
        self.assertEqual({item["name"] for item in bridge.list_tools()},
                         {"read_cash_transactions", "describe_read"})
        self.assertEqual(bridge.call_tool("read_cash_transactions", {"plan": {"fields": ["amount"]}})["total_count"], 0)
        with self.assertRaises(AssistantToolError):
            bridge.call_tool("action_cash_transaction_create", {})
        with self.assertRaises(AssistantToolError):
            bridge.call_tool("describe_read", {"resource": "read_tender_selection_tender_history"})
        with self.assertRaises(AssistantToolError):
            bridge.call_tool("action_status", {"request_id": 1})
        empty = MCPReadBridge(actor_id=self.actor.pk, scopes={}, all_resources=True, allowed_tools=[])
        self.assertEqual(empty.list_tools(), [])
        with self.assertRaises(AssistantToolError):
            empty.call_tool("read_cash_transactions", {"plan": {"fields": ["amount"]}})

    def test_live_grant_contains_both_tender_refresh_buttons_and_proposes_only(self):
        from mysite.hermes_private_mcp import _grant
        names = {item["name"] for item in _grant(self.actor.pk).list_tools()}
        self.assertEqual(names, {item["name"] for item in self.bridge.list_tools()})
        self.assertIn("action_tender_pull_incoming", names)
        self.assertIn("action_tender_analyze", names)
        with patch("tender_selection.business_capabilities.pull_tenders_now",
                   return_value={"ok": True, "started": True, "background": True}) as executor:
            proposal = self.bridge.call_tool("action_tender_pull_incoming", {})
            executor.assert_not_called()
            self.assertEqual(proposal["status"], "waiting_confirmation")
            url = reverse("assistant_conversation_action_confirm",
                          args=[self.conversation.pk, proposal["request_id"]])
            self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
            executor.assert_called_once()
            self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
            executor.assert_called_once()

    def test_single_tender_refresh_requires_confirmation_and_is_not_replayed(self):
        from tender_selection.models import Tender
        tender = Tender.objects.create(purchase_number="MCP-REFRESH-1", title="Test")
        with patch("tender_selection.business_capabilities.refresh_document_analysis",
                   return_value={"ok": True, "started": True, "background": True}) as executor:
            proposal = self.bridge.call_tool("action_tender_analyze", {"tender_id": tender.pk})
            executor.assert_not_called()
            self.assertEqual(proposal["status"], "waiting_confirmation")
            url = reverse("assistant_conversation_action_confirm",
                          args=[self.conversation.pk, proposal["request_id"]])
            self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
            executor.assert_called_once()
            self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
            executor.assert_called_once()

    def test_private_hermes_bridge_proposes_only_during_owner_turn(self):
        from mysite.hermes_private_mcp import _grant
        from tender_selection.models import Tender
        tender = Tender.objects.create(purchase_number="MCP-PRIVATE-REFRESH", title="Test")
        with patch.dict("os.environ", {"PSADMIN_AGENT_MODE": "hermes"}):
            chat = create_conversation(self.actor)
            self.assertEqual(chat.engine_key, "hermes")
            private = _grant(self.actor.pk)
            operations = [
                ("action_tender_pull_incoming", {},
                 "tender_selection.business_capabilities.pull_tenders_now", (self.actor,)),
                ("action_tender_analyze", {"tender_id": tender.pk},
                 "tender_selection.business_capabilities.refresh_document_analysis", (self.actor, tender.pk)),
            ]
            for name, args, target, expected_args in operations:
                with self.subTest(name=name), patch(target, return_value={"started": True}) as executor:
                    with self.assertRaisesMessage(AssistantToolError, "No active owner turn"):
                        private.call_tool(name, args)
                    chat.context["hermes_turn"] = {"state": "running", "started_at": timezone.now().isoformat()}
                    chat.save(update_fields=["context"])
                    proposal = private.call_tool(name, args)
                    self.assertEqual(proposal["status"], "waiting_confirmation")
                    executor.assert_not_called()
                    url = reverse("assistant_conversation_action_confirm",
                                  args=[chat.pk, proposal["request_id"]])
                    self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 409)
                    executor.assert_not_called()
                    chat.context["hermes_turn"]["state"] = "completed"
                    chat.save(update_fields=["context"])
                    self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
                    executor.assert_called_once_with(*expected_args)
                    self.assertEqual(self.client.post(url, {"accept": "yes"}).status_code, 200)
                    executor.assert_called_once()
