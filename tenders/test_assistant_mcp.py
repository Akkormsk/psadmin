from datetime import date
from importlib.util import find_spec
from unittest import skipUnless

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from cash.models import CashTransaction
from .assistant_mcp import MCPReadBridge, ReadScope, build_mcp_read_server
from .assistant_tools import AssistantToolError, execute_tool


class MCPReadBridgeTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("mcp-fixture", "mcp@example.test", "fixture-password")
        self.manager = get_user_model().objects.create_user("mcp-manager")
        self.rows = [CashTransaction.objects.create(
            operation_date=date(2026, 12, 7), account="cash", direction="expense",
            amount=str(i), reason="synthetic", created_by=self.owner,
        ) for i in (10, 20, 100)]
        self.scope = ReadScope(tuple(row.pk for row in self.rows[:2]), ("amount", "direction"))
        self.bridge = MCPReadBridge(actor_id=self.owner.pk, scopes={"cash.transactions": self.scope})
        self.tool = "read_cash_transactions"

    def test_discovery_comes_from_registry_and_has_no_actions(self):
        tools = self.bridge.list_tools()
        self.assertEqual([tool["name"] for tool in tools], [self.tool])
        self.assertIn("amount", tools[0]["input_schema"]["properties"]["plan"]["properties"]["fields"]["items"]["enum"])
        with self.assertRaises(AssistantToolError):
            self.bridge.call_tool("cash_transaction_create", {"plan": {}})
        self.assertEqual(CashTransaction.objects.count(), 3)

    def test_real_shared_executor_and_exact_scope(self):
        plan = {"fields": ["id", "amount"], "order_by": "-amount", "limit": 1,
                "aggregates": [{"op": "sum", "field": "amount"}]}
        actual = self.bridge.call_tool(self.tool, {"plan": plan})
        expected = execute_tool("read", self.owner, {"plan": {**plan, "entity": "cash.CashTransaction",
            "filters": [{"field": "id", "op": "in", "value": list(self.scope.record_ids)}]}})
        self.assertEqual(actual, expected)
        self.assertEqual(actual["total_count"], 2)
        self.assertEqual(actual["records"][0]["id"], self.rows[1].pk)
        self.assertEqual(float(actual["aggregates"]["sum_amount"]), 30)

    def test_empty_scope_and_attempted_expansion(self):
        result = self.bridge.call_tool(self.tool, {"plan": {"fields": ["id"], "filters": [
            {"field": "id", "op": "eq", "value": self.rows[2].pk}]}})
        self.assertEqual(result["records"], [])
        empty = MCPReadBridge(actor_id=self.owner.pk, scopes={"cash.transactions": ReadScope((), ("amount",))})
        self.assertEqual(empty.call_tool(self.tool, {"plan": {"fields": ["id"]}})["total_count"], 0)
        for plan in ({"fields": ["id"], "entity": "cash.BankPayment"},
                     {"fields": ["reason"]}, {"fields": ["id"], "order_by": "reason"},
                     {"fields": ["id"], "filters": [{"field": "reason", "op": "eq", "value": "synthetic"}]},
                     {"fields": ["id"], "aggregates": [{"op": "count", "field": "reason"}]},
                     {"fields": ["id"], "search": "synthetic"}):
            with self.subTest(plan=plan), self.assertRaises(AssistantToolError):
                self.bridge.call_tool(self.tool, {"plan": plan})

    def test_authorization_rechecked(self):
        other = MCPReadBridge(actor_id=self.manager.pk, scopes={"cash.transactions": self.scope})
        with self.assertRaises(AssistantToolError):
            other.list_tools()
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        with self.assertRaises(AssistantToolError):
            self.bridge.call_tool(self.tool, {"plan": {"fields": ["id"]}})

    @skipUnless(find_spec('mcp'), 'MCP SDK installed in dedicated contract CI')
    def test_official_mcp_client_in_memory(self):
        from mcp import Client

        async def exercise():
            async with Client(build_mcp_read_server(self.bridge)) as client:
                tools = await client.list_tools()
                self.assertEqual([tool.name for tool in tools.tools], [self.tool])
                result = await client.call_tool(self.tool, {"plan": {"fields": ["id", "amount"]}})
                self.assertFalse(result.is_error)
                self.assertEqual(result.structured_content["total_count"], 2)
                rejected = await client.call_tool(self.tool, {"plan": {"fields": ["reason"]}})
                self.assertTrue(rejected.is_error)

        async_to_sync(exercise)()
