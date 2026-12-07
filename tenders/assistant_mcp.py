"""Offline-first MCP READ bridge. No HTTP route, credentials or write tools.

An authenticated host must supply its own actor and an explicit, immutable
record/field scope. Tool arguments cannot grant or expand that scope.
"""
from copy import deepcopy
from dataclasses import dataclass
import json

from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from asgiref.sync import sync_to_async

from .assistant_read import MAX_ROWS, input_schema
from .assistant_tools import (
    AssistantToolError, available_resources, execute_tool, _function_definition,
)


@dataclass(frozen=True)
class ReadScope:
    record_ids: tuple[int, ...]
    fields: tuple[str, ...]


class MCPReadBridge:
    def __init__(self, *, actor_id, scopes):
        self.actor_id = actor_id
        self.scopes = {}
        for resource_id, scope in scopes.items():
            if (not isinstance(scope, ReadScope)
                    or len(scope.record_ids) > MAX_ROWS
                    or any(type(pk) is not int or pk <= 0 for pk in scope.record_ids)
                    or not scope.fields
                    or any(not isinstance(f, str) or not f or "." in f for f in scope.fields)):
                raise AssistantToolError("Invalid MCP READ scope")
            self.scopes[resource_id] = ReadScope(tuple(scope.record_ids), tuple(scope.fields))

    def _actor(self):
        actor = get_user_model().objects.filter(pk=self.actor_id, is_active=True, is_superuser=True).first()
        if actor is None:
            raise AssistantToolError("MCP READ access denied")
        return actor

    def _tools(self, actor):
        result = {}
        for resource in available_resources(actor):
            scope = self.scopes.get(resource["id"])
            if scope is None:
                continue
            # Reuse the existing READ declaration/schema converter. Limit the
            # offline pilot to explicit fields, filters, sorting and aggregates.
            declaration = input_schema()
            allowed = {"fields", "filters", "order_by", "limit", "aggregates", "group_by"}
            declaration["plan"]["properties"] = {
                k: v for k, v in declaration["plan"]["properties"].items() if k in allowed
            }
            fields = sorted({"id", *scope.fields})
            description = resource["description"] + " Разрешённые поля: " + ", ".join(fields)
            name, definition = _function_definition("read:" + resource["id"], description, declaration)
            schema = definition["function"]["parameters"]
            plan_schema = schema["properties"]["plan"]
            plan_schema["required"] = ["fields"]
            plan_schema["properties"]["fields"] = {
                "type": "array", "minItems": 1, "items": {"type": "string", "enum": fields},
            }
            if name in result:
                raise AssistantToolError("MCP tool name collision")
            result[name] = (resource, scope, {"name": name, "description": description,
                                              "input_schema": schema})
        return result

    def list_tools(self):
        return [entry[2] for entry in self._tools(self._actor()).values()]

    def call_tool(self, name, arguments):
        actor = self._actor()
        entry = self._tools(actor).get(name)
        if entry is None:
            raise AssistantToolError("MCP tool unavailable")
        resource, scope, _schema = entry
        if (not isinstance(arguments, dict) or set(arguments) != {"plan"}
                or not isinstance(arguments["plan"], dict)):
            raise AssistantToolError("Invalid MCP READ arguments")
        plan = deepcopy(arguments["plan"])
        if set(plan) - {"fields", "filters", "order_by", "limit", "aggregates", "group_by"}:
            raise AssistantToolError("MCP READ parameter not permitted")
        fields = {"id", *scope.fields}
        requested = plan.get("fields")
        if not isinstance(requested, list) or not requested or any(
                not isinstance(f, str) or f not in fields for f in requested):
            raise AssistantToolError("MCP READ field not permitted")
        for key in ("filters", "aggregates"):
            items = plan.get(key)
            if items is not None and (not isinstance(items, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get("field"), str)
                    or item["field"] not in fields for item in items)):
                raise AssistantToolError("MCP READ field not permitted")
        order = plan.get("order_by")
        if order is not None:
            order = [order] if isinstance(order, str) else order
            if not isinstance(order, list) or any(
                    not isinstance(f, str) or f.lstrip("-") not in fields for f in order):
                raise AssistantToolError("MCP READ field not permitted")
        groups = plan.get("group_by")
        if groups is not None and (not isinstance(groups, list) or any(
                not isinstance(f, str) or f not in fields for f in groups)):
            raise AssistantToolError("MCP READ field not permitted")
        # Scope is always intersected, before filtering, sorting and aggregation.
        # An empty scope remains empty, never a global query.
        plan["entity"] = resource["entity"]
        plan["filters"] = [*(plan.get("filters") or []),
                           {"field": "id", "op": "in", "value": list(scope.record_ids)}]
        return execute_tool("read", actor, {"plan": plan})


def build_mcp_read_server(bridge):
    """Official SDK adapter, intentionally not mounted on Django or a network."""
    from mcp.server import Server
    from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

    async def list_tools(_ctx, _params):
        items = await sync_to_async(bridge.list_tools, thread_sensitive=True)()
        return ListToolsResult(tools=[Tool(**item) for item in items])

    async def call_tool(_ctx, params):
        try:
            result = await sync_to_async(bridge.call_tool, thread_sensitive=True)(
                params.name, params.arguments or {})
            data = json.loads(json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False))
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
                                  structured_content=data)
        except AssistantToolError:
            return CallToolResult(content=[TextContent(type="text", text="MCP READ rejected")], is_error=True)

    return Server("PSADMIN", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)
