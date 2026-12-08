"""Registry-backed MCP bridge. Restricted READ by default; ACTION proposals opt-in.

An authenticated host must supply its own actor and an explicit, immutable
record/field scope. Tool arguments cannot grant or expand that scope.
"""
from copy import deepcopy
from dataclasses import dataclass
import json

from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from asgiref.sync import sync_to_async

from .business_read import MAX_ROWS, ReadPlanError, compact_read_fields, input_schema
from .model_call_policy import ModelCallDenied, forbid_model_calls

MAX_MCP_RESULT_BYTES = 512 * 1024
READ_PLAN_LIMITS = {"fields": 32, "filters": 16, "aggregates": 12, "group_by": 3, "order_by": 8}
from .business_registry import (
    AssistantToolError, available_resources, execute_tool, tool_name,
    public_json_schema, published_business_actions, required_input_names,
)


@dataclass(frozen=True)
class ReadScope:
    record_ids: tuple[int, ...]
    fields: tuple[str, ...]


class MCPReadBridge:
    def __init__(self, *, actor_id, scopes, all_resources=False, conversation_id=None, actions=False,
                 allowed_tools=None):
        if (all_resources and scopes) or (actions and (not all_resources or conversation_id is None)):
            raise AssistantToolError("MCP grant configuration invalid")
        self.actor_id = actor_id
        self.all_resources = all_resources is True
        self.conversation_id = conversation_id
        self.actions = actions is True
        if allowed_tools is not None and (not isinstance(allowed_tools, (list, tuple, set, frozenset))
                or any(not isinstance(name, str) or not name for name in allowed_tools)):
            raise AssistantToolError("Invalid MCP tool grant")
        self.allowed_tools = None if allowed_tools is None else frozenset(allowed_tools)
        self.scopes = {}
        for resource_id, scope in scopes.items():
            if (not isinstance(scope, ReadScope)
                    or len(scope.record_ids) > MAX_ROWS
                    or any(type(pk) is not int or pk <= 0 for pk in scope.record_ids)
                    or not scope.fields
                    or any(not isinstance(f, str) or not f or "." in f for f in scope.fields)):
                raise AssistantToolError("Invalid MCP READ scope")
            self.scopes[resource_id] = ReadScope(tuple(scope.record_ids), tuple(scope.fields))

    def _permitted(self, name):
        return self.allowed_tools is None or name in self.allowed_tools

    def _actor(self):
        actor = get_user_model().objects.filter(pk=self.actor_id, is_active=True, is_superuser=True).first()
        if actor is None:
            raise AssistantToolError("MCP READ access denied")
        return actor

    def _tools(self, actor, *, name_filter=None):
        result = {}
        for resource in available_resources(actor):
            name = tool_name("read:" + resource["id"])
            if not self._permitted(name) or (name_filter is not None and name != name_filter):
                continue
            scope = self.scopes.get(resource["id"])
            if scope is None and not self.all_resources:
                continue
            if self.all_resources:
                declaration = input_schema()
                properties = declaration["plan"]["properties"]
                properties.pop("entity", None)
                metadata = compact_read_fields(resource["entity"])
                def describe_field(field):
                    label = f"{field['name']} — {field['label']}"
                    choices = field.get("choices", [])
                    if choices and len(choices) <= 12:
                        values = "; ".join(f"{choice['value']} = {choice['label']}" for choice in choices)
                        if len(values) <= 400:
                            label += " (" + values + ")"
                    return label
                labels = "; ".join(describe_field(field) for field in metadata["fields"])
                properties["fields"]["description"] = "Имена полей: " + labels + ". Для полей связей используйте describe_read с relation."
                properties["view"]["description"] = "Представление (необязательно): " + ("; ".join(f"{v['id']} — {v['label']}" for v in metadata["views"]) or "нет; оставьте пустым")
                properties["group_by"] = {"type": "array", "required": False, "item": {
                    "any_of": ["string", {"type": "object", "properties": {
                        "field": "string", "period": ["day", "week", "month", "quarter", "year"]}}]}}
                schema = public_json_schema(declaration)
                schema["properties"]["plan"]["required"] = ["fields"]
                schema["properties"]["plan"]["properties"]["fields"] = {
                    "type": "array", "minItems": 1, "maxItems": READ_PLAN_LIMITS["fields"],
                    "items": {"type": "string"}, "description": properties["fields"]["description"]}
                name = tool_name("read:" + resource["id"])
                if name in result:
                    raise AssistantToolError("MCP tool name collision")
                result[name] = (resource, None, {"name": name, "description": resource["description"]
                    + " Чтение и аналитика: выбери поля из fields; фильтры, сортировка, суммы и группировка выполняются в базе. В ответе пользователю используй деловые названия, не внутренние ID и коды; учитывай область агрегатов.",
                    "input_schema": schema})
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
            name = tool_name("read:" + resource["id"])
            schema = public_json_schema(declaration)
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

    def _action_tools(self, actor, *, name_filter=None):
        if not self.actions:
            return {}
        result = {}
        for tool in published_business_actions(actor):
            name = tool_name("action:" + tool["id"])
            if not self._permitted(name) or (name_filter is not None and name != name_filter):
                continue
            if name in result:
                raise AssistantToolError("MCP tool name collision")
            result[name] = (tool, {"name": name, "description": tool["description"]
                + (" После подтверждения: " + tool["model_effect"] if tool["model_effect"] else "")
                + (" Выполняет чтение или расчёт без подтверждения и без записи." if tool["mcp_direct_read"]
                   else " Создаёт запрос подтверждения владельцем; не исполняет действие."),
                "input_schema": public_json_schema(tool["input_schema"],
                    required=required_input_names(tool["id"]))})
        return result

    def list_tools(self):
        return self._catalogue(self._actor())

    def _catalogue(self, actor):
        reads = self._tools(actor)
        actions = self._action_tools(actor)
        result = [entry[2] for entry in reads.values()] + [entry[1] for entry in actions.values()]
        if self.all_resources and reads and self._permitted("describe_read"):
            result.append({"name": "describe_read", "description": "Необязательная справка о типах полей, значениях справочников и полях конкретной связи READ. Обычное чтение не требует этого вызова.",
                           "input_schema": {"type": "object", "properties": {"resource": {"type": "string",
                               "enum": sorted(reads)}, "relation": {"type": "string", "description": "Имя разрешённой связи, если нужно раскрыть её поля"}}, "required": ["resource"], "additionalProperties": False}})
        if self.actions and self._permitted("action_status"):
            result.append({"name": "action_status", "description": "Статус и сохранённая квитанция своего запроса подтверждения.",
                           "input_schema": {"type": "object", "properties": {"request_id": {"type": "integer"}},
                               "required": ["request_id"], "additionalProperties": False}})
        if len({item["name"] for item in result}) != len(result):
            raise AssistantToolError("MCP tool name collision")
        return result

    def call_tool(self, name, arguments):
        try:
            with forbid_model_calls():
                return self._call_tool(name, arguments)
        except ModelCallDenied as exc:
            raise AssistantToolError("Undeclared model call blocked") from exc

    def _call_tool(self, name, arguments):
        actor = self._actor()
        if not isinstance(name, str) or not self._permitted(name):
            raise AssistantToolError("MCP tool unavailable")
        if name == "describe_read" and self.all_resources:
            if (not isinstance(arguments, dict) or set(arguments) - {"resource", "relation"}
                    or not isinstance(arguments.get("resource"), str)
                    or ("relation" in arguments and not isinstance(arguments["relation"], str))):
                raise AssistantToolError("Invalid READ description request")
            entry = self._tools(actor, name_filter=arguments["resource"]).get(arguments["resource"])
            if entry is None:
                raise AssistantToolError("MCP resource unavailable")
            resource = entry[0]
            try:
                metadata = compact_read_fields(resource["entity"], arguments.get("relation"))
            except ReadPlanError as exc:
                raise AssistantToolError(str(exc)) from exc
            return {"resource": resource["id"], "metadata": metadata,
                    "filter_operators": ["eq", "in", "isnull", "contains", "gte", "gt", "lte", "lt"],
                    "date_format": "YYYY-MM-DD; datetime ISO-8601 with timezone",
                    "note": "Use exact field names and choice values; contains for text, ranges for numbers/dates."}
        if self.actions:
            from .business_action_requests import prepare_action, action_status
            if name == "action_status":
                if not isinstance(arguments, dict) or set(arguments) != {"request_id"} or type(arguments["request_id"]) is not int:
                    raise AssistantToolError("Invalid action status request")
                return action_status(actor, self.conversation_id, arguments["request_id"])
            action = self._action_tools(actor, name_filter=name).get(name)
            if action is not None:
                from jsonschema import Draft202012Validator
                if not Draft202012Validator(action[1]["input_schema"]).is_valid(arguments):
                    raise AssistantToolError("Invalid action parameters")
                if action[0]["mcp_direct_read"]:
                    return execute_tool(action[0]["id"], actor, arguments)
                return prepare_action(actor, self.conversation_id, action[0]["id"], arguments)
        entry = self._tools(actor, name_filter=name).get(name)
        if entry is None:
            raise AssistantToolError("MCP tool unavailable")
        resource, scope, _schema = entry
        if (not isinstance(arguments, dict) or set(arguments) != {"plan"}
                or not isinstance(arguments["plan"], dict)):
            raise AssistantToolError("Invalid MCP READ arguments")
        plan = deepcopy(arguments["plan"])
        for key, maximum in READ_PLAN_LIMITS.items():
            value = plan.get(key)
            if isinstance(value, list) and len(value) > maximum:
                raise AssistantToolError("MCP READ plan exceeds complexity limit")
        if scope is None and self.all_resources:
            if "entity" in plan or not isinstance(plan.get("fields"), list) or not plan["fields"]:
                raise AssistantToolError("Explicit READ fields required")
            plan["entity"] = resource["entity"]
            return execute_tool("read", actor, {"plan": plan})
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


def model_read_payload(result):
    """Keep canonical values and provenance; expose only nonduplicated presentation."""
    if not isinstance(result, dict):
        return result
    payload = {key: value for key, value in result.items() if key != "display"}
    display = result.get("display") or {}
    if display.get("fields"):
        payload["field_labels"] = {field["name"]: field["label"] for field in display["fields"]}
    records = result.get("records") or []
    shown = display.get("records") or []
    if shown and len(shown) == len(records):
        changed = [{key: value for key, value in row.items()
                    if key in raw and value != raw[key]} for raw, row in zip(records, shown)]
        if any(changed):
            payload["display_values"] = changed
    return payload


def build_mcp_read_server(bridge):
    """Official SDK adapter for READ and optional owner-confirmed ACTION proposals."""
    from mcp.server import Server
    from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

    async def list_tools(_ctx, _params):
        items = await sync_to_async(bridge.list_tools, thread_sensitive=True)()
        return ListToolsResult(tools=[Tool(**item) for item in items])

    async def call_tool(_ctx, params):
        try:
            result = await sync_to_async(bridge.call_tool, thread_sensitive=True)(
                params.name, params.arguments or {})
            if params.name.startswith("read_") and isinstance(result, dict):
                # Preserve canonical values and compact human-facing labels without duplicated rows.
                # Retain provenance, count, comparisons and aggregate scope.
                result = model_read_payload(result)
            encoded = json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > MAX_MCP_RESULT_BYTES:
                raise AssistantToolError("MCP result too large; request fewer fields or rows")
            data = json.loads(encoded)
            return CallToolResult(content=[TextContent(type="text", text=encoded)],
                                  structured_content=data)
        except AssistantToolError as exc:
            # Only READ validation errors for the unrestricted synthetic grant
            # may contain public field hints. Never echo unknown user values,
            # internal exception details, or fields outside a restricted grant.
            message = "MCP request rejected: check tool parameters and permitted scope."
            if bridge.all_resources and isinstance(exc.__cause__, ReadPlanError):
                message = str(exc.__cause__)[:1000]
            return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)

    return Server("PSADMIN", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)


def audit_mcp_catalogue(user):
    """Pure inventory audit: no user lookup, MCP SDK, network, or DB execution."""
    from .business_registry import available_capability_map
    capabilities = {capability["id"]: capability["kind"]
                    for area in available_capability_map(user)
                    for capability in area["capabilities"]}
    expected = {"describe_read", "action_status"}
    for identifier, kind in capabilities.items():
        prefix = identifier if kind == "read" else "action:" + identifier
        name = tool_name(prefix)
        expected.add(name)
    bridge = MCPReadBridge(actor_id=None, scopes={}, all_resources=True,
                           conversation_id=0, actions=True)
    actual = {tool["name"] for tool in bridge._catalogue(user)}
    return sorted(expected - actual), sorted(actual - expected)
