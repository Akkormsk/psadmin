"""Legacy-only Function Calling adapter. No registration in the shared MCP catalogue."""
from __future__ import annotations
import json
from copy import deepcopy
from typing import Any
from tenders import business_registry as _business
from tenders.business_registry import *
from tenders.business_registry import _schema_type, _nullable, read_input_schema, _plan_references, _reference_model, _reference_values


def __getattr__(name):
    return getattr(_business, name)


def available_tools(user):
    legacy = [
        {"id": "assistant.capabilities", "name": "Доступные возможности",
         "description": "Показывает фактически зарегистрированные действия.",
         "input_schema": {"type": "object"}, "read_only": True,
         "requires_confirmation": False, "available": True, "ui": None,
         "source": "legacy_agent.tools.available_tools", "areas": ["assistant"],
         "model_effect": "", "mcp_direct_read": False},
        {"id": "assistant.catalog", "name": "Энциклопедия возможностей PSADMIN",
         "description": "Показывает автоматически собранные бизнес-модели и зарегистрированные реальные действия.",
         "input_schema": {"type": "object"}, "read_only": True,
         "requires_confirmation": False, "available": user.is_superuser, "ui": None,
         "source": "legacy_agent.tools.catalog", "areas": ["assistant"],
         "model_effect": "", "mcp_direct_read": False},
    ]
    return legacy + _business.available_tools(user)


def workflow_catalog(user, actions=None):
    return _business.workflow_catalog(user, available_tools(user) if actions is None else actions)


def catalog(user):
    from tenders.business_read import catalogue
    actions = available_tools(user)
    return {"models": catalogue(), "actions": actions, "workflows": workflow_catalog(user, actions)}


def validate_tool_call(identifier, user, payload):
    if identifier not in {"assistant.capabilities", "assistant.catalog"}:
        return _business.validate_tool_call(identifier, user, payload)
    if identifier == "assistant.catalog" and not user.is_superuser:
        raise AssistantToolError("Недостаточно прав для этого действия")
    if not isinstance(payload, dict) or set(payload) - {"type"}:
        raise AssistantToolError("Некорректные параметры действия")
    if payload.get("type") is not None and not isinstance(payload["type"], dict):
        raise AssistantToolError("Поле type должно быть объектом")


def execute_tool(identifier, user, payload, *, confirmed=False):
    if identifier not in {"assistant.capabilities", "assistant.catalog"}:
        return _business.execute_tool(identifier, user, payload, confirmed=confirmed)
    validate_tool_call(identifier, user, payload)
    if identifier == "assistant.capabilities":
        return {"tools": available_tools(user)}
    return catalog(user)


def capability_map_text(capability_map: list[dict[str, Any]]) -> str:
    """Render the discovery view without repeating JSON keys for every item."""
    sections = []
    for area in capability_map:
        capabilities = "\n".join(
            f"- {item['id']} | {item['kind']} | {item['name']} — {item['description']}"
            + (" | confirmation required" if item["requires_confirmation"] else "")
            + (" | existing references: " + json.dumps(item["references"], ensure_ascii=False, separators=(",", ":"))
               if item.get("references") else "")
            for item in area["capabilities"]
        )
        sections.append(
            f"[{area['id']}] {area['name']} — {area['description']}"
            + (f"\n{capabilities}" if capabilities else "\n- no available capabilities")
        )
    common = "Все READ поддерживают фильтры, сортировку, группировку и агрегаты count/sum/avg/min/max по разрешённым полям."
    return common + "\n" + "\n".join(sections)


def _function_definition(identifier, description, input_schema):
    name = tool_name(identifier)
    properties, required, strict = {}, [], True
    for key, declared in input_schema.items():
        schema, optional, compatible = _schema_type(declared)
        if optional:
            schema = _nullable(schema)
        properties[key] = schema
        required.append(key)
        strict = strict and compatible
    function = {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object", "properties": properties,
            "required": required, "additionalProperties": False,
        },
    }
    if strict:
        function["strict"] = True
    return name, {"type": "function", "function": function}


def _resource_read_schema(resource):
    schema = deepcopy(read_input_schema(resource["entity"]))
    plan = schema["plan"]
    plan["properties"].pop("entity", None)
    return schema


def openai_functions(user, *, area_id=None, resource_id=None, capability_id=None, planned=True):
    """Expose one discovery layer or one selected capability at a time."""
    definitions, names = [], {}
    capability_ids = sorted({
        capability["id"]
        for area in available_areas(user)
        for capability in available_capabilities(user, area["id"])
    })

    name, definition = _function_definition(
        "assistant.plan",
        "Saves the task plan before business tools. Revise only the route within the same task; an independent request requires assistant.cancel(new_task=true) first. Each capability_id names a published capability, not an area.",
        {"plan": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "minLength": 1},
                "revision_reason": {"type": "string", "required": False, "description": "Reason for a route change within the same task; null initially. Argument corrections keep the plan; an independent request requires assistant.cancel(new_task=true)."},
                "steps": {
                    "type": "array", "minItems": 1,
                    "item": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "minLength": 1},
                            "capability_id": {"type": "string", "enum": capability_ids},
                            "objective": {"type": "string", "minLength": 1},
                            "expected_result": {"type": "string", "minLength": 1},
                            "reference_sources": {"type": "array", "required": False,
                                "description": "READ: [] for new search, [{parameter: records, read_id: source}] for a prior selection. ACTION: reference sources. Use earlier READ step or saved source_id.",
                                "item": {"type": "object", "properties": {
                                    "parameter": "string", "read_id": "string"}, "additional_properties": False}},
                        },
                        "additional_properties": False,
                    },
                },
            },
            "additional_properties": False,
        }},
    )
    definitions.append(definition)
    names[name] = "assistant.plan"

    if not planned:
        name, definition = _function_definition(
            "assistant.chat",
            "Ответ на обычный разговор, не требующий бизнес-данных или действий. Не используй для бизнес-уточнений: сначала assistant.plan.",
            {"answer": {"type": "string", "minLength": 1}},
        )
        definitions.append(definition)
        names[name] = "assistant.chat"
        return definitions, names

    for identifier, description, schema in (
        ("assistant.ask", "Continues dialogue within the active task: responds to the user, asks for clarification when needed, and waits for the next message. Does not complete the task.",
         {"question": {"type": "string", "minLength": 1}}),
        ("assistant.cancel", "Closes the active task. Use new_task=true BEFORE answering or planning an independent request, including a self-contained question. Use false for whole-task cancellation. Argument/preview corrections before cancellation continue the same task; the Cancel button closes it in the backend.",
         {"reason": {"type": "string", "minLength": 1}, "answer": {"type": "string", "minLength": 1}, "new_task": "boolean"}),
    ):
        name, definition = _function_definition(identifier, description, schema)
        definitions.append(definition)
        names[name] = identifier

    name, definition = _function_definition(
        "assistant.finish",
        "Передаёт окончательный ответ пользователю только после выполнения актуального плана. Не используй для вопросов, пауз или промежуточных результатов.",
        {"answer": {"type": "string", "minLength": 1}},
    )
    definitions.append(definition)
    names[name] = "assistant.finish"
    names["assistant_select_area"] = "assistant.select_area"
    names["assistant_select_capability"] = "assistant.select_capability"

    capability_id = capability_id or (f"read:{resource_id}" if resource_id is not None else None)
    if capability_id is not None:
        area, capability = capability_for_user(user, capability_id)
        if area is None or capability is None:
            raise AssistantToolError("Недоступная возможность раздела")
        if capability["kind"] == "read":
            resource = next(item for item in available_resources(user, area["id"]) if item["id"] == capability["resource_id"])
            identifier = capability["id"]
            description = f"Читает «{resource['name']}». {resource['description']} Используй только разрешённые поля и значения из схемы."
            schema = _resource_read_schema(resource)
        else:
            tool = next(item for item in available_tools(user) if item["id"] == capability["id"] and item["available"])
            identifier = tool["id"]
            description = tool["description"]
            schema = deepcopy(tool["input_schema"])
        name, definition = _function_definition(
            identifier, description, schema,
        )
        if name in names:
            raise RuntimeError("OpenAI function name collision")
        definitions.append(definition)
        names[name] = identifier
    return definitions, names


