"""Browser-managed, TEST-only explicit grants from the shared registry."""
import hashlib
import secrets
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import ExternalMCPGrant
from tenders.business_registry import available_areas, available_resources, published_business_actions, tool_name

PILOT_CALCULATE = "action_calculator_sheet_calculate"
PILOT_CASH_CREATE = "action_cash_transaction_create"



def read_options(user):
    return sorted(
        [(tool_name("read:" + r["id"]), r["name"]) for r in available_resources(user)],
        key=lambda item: item[1],
    )


def external_action_catalogue(user):
    """Only published shared actions; no raw execution or confirmation tool."""
    return {tool_name("action:" + t["id"]): t for t in published_business_actions(user)
            if t["mcp_direct_read"] or t["requires_confirmation"] or t["read_only"]}


def tool_switches(grant):
    """Defaults preserve existing grants, including integrations without a profile."""
    from .models import AssistantProfile
    return AssistantProfile.objects.filter(grant_id=grant.pk).values_list(
        "read_enabled", "write_enabled").first() or (True, True)


def effective_tools(grant, actions=None):
    """The switch can only narrow the explicit grant, never add rights."""
    if actions is None:
        actions = external_action_catalogue(grant.owner)
    read_enabled, write_enabled = tool_switches(grant)
    return frozenset(name for name in grant.tools if (
        (read_enabled if actions[name]["mcp_direct_read"] else write_enabled)
        if name in actions else (read_enabled and name.startswith("read_"))
    ))


def action_options(user):
    return sorted([(name, t["name"]) for name, t in external_action_catalogue(user).items()],
                  key=lambda item: item[1])



# Presentation only: the registry remains the authority for tool membership.
# The tenders Django app contains three business sections in the site navigation.
_SECTION_INFO = {
    "tender_selection": ("Тендеры", "Входящие, архив, документы"),
    "orders": ("Расчёты заказов", "Товары, цены, сметы и экономика"),
    "calculator": ("Калькуляторы", "Прайсы, настройки, расчёты"),
    "cash": ("Касса", "Поступления и расходы"),
    "finance": ("Финансы", "Финансовые периоды и расходы"),
    "payroll": ("Зарплата", "Закрытые заказы и макеты"),
    "production": ("Производство и данные", "Контрагенты, каталоги, маршруты"),
    "workboards": ("Задачи и доски", "Карточки, задачи, этапы"),
}


def _permission_section(item):
    areas = tuple(sorted(set(item["areas"])))
    if len(areas) != 1:
        # Shared functions get their own explicitly selected row. Neither
        # constituent application's checkbox grants a shared permission.
        return "shared:" + "+".join(areas)
    area = areas[0]
    if area == "tenders":
        prefix, _, identifier = item["id"].partition(".")
        if prefix == "workboard" or identifier.startswith(("workboard", "task")):
            return "workboards"
        if prefix in {"tender", "estimate"} or identifier.startswith(("tender_", "estimate")) or identifier == "settings":
            return "orders"
        return "production"
    return area


def permission_rows(user, selected=()):
    """Disjoint groups of the existing explicit tool grants, never new grants.

    A previously granted subset stays a subset until the user toggles its cell.
    Newly registered actions stay ungranted until the owner selects them.
    """
    selected = set(selected or ())
    area_names = {area["id"]: area["name"] for area in available_areas(user)}
    groups = {key: {"read": [], "write": []} for key in _SECTION_INFO}
    for item in available_resources(user):
        section = _permission_section(item)
        groups.setdefault(section, {"read": [], "write": []})["read"].append(
            (tool_name("read:" + item["id"]), item["name"]))
    for name, item in external_action_catalogue(user).items():
        section = _permission_section(item)
        kind = "read" if item["mcp_direct_read"] else "write"
        groups.setdefault(section, {"read": [], "write": []})[kind].append((name, item["name"]))

    def cell(items):
        tools = [{"name": name, "label": label, "checked": name in selected}
                 for name, label in sorted(items)]
        count = sum(tool["checked"] for tool in tools)
        return {"tools": tools, "checked": bool(tools) and count == len(tools),
                "partial": 0 < count < len(tools), "count": count}

    result = []
    for key, group in groups.items():
        if not group["read"] and not group["write"]:
            continue
        if key.startswith("shared:"):
            label = " / ".join(_SECTION_INFO.get(area, (area_names.get(area, area), ""))[0]
                               for area in key[7:].split("+"))
            label += " — общие"
            description = "Общие данные и функции. Доступ выбирается отдельно."
        else:
            label, description = _SECTION_INFO.get(key, (area_names.get(key, key), "Данные приложения"))
        result.append({"id": key, "label": label, "description": description,
                       "cells": [{"kind": kind, **cell(group[kind])} for kind in ("read", "write")]})
    return result


def _validated_tools(user, tools):
    allowed = dict(read_options(user) + action_options(user))
    if not tools or len(tools) > 128 or not set(tools) <= allowed.keys():
        raise ValueError("Выберите разрешённые инструменты.")
    return sorted(set(tools))


@transaction.atomic
@sensitive_variables("api_token", "token")
def issue_grant(user, name, tools, days, *, api_url="", api_token="", api_model="", api_kind="chat_completions"):
    if not user.is_active or not user.is_superuser:
        raise PermissionDenied
    from mysite.external_mcp import _enabled
    if not _enabled():
        raise ValueError("Внешний MCP выключен на этом сервере.")
    name = name.strip()
    if not name or len(name) > 120 or days not in (None, 1, 7, 30):
        raise ValueError("Укажите название и срок действия.")
    tools = _validated_tools(user, tools)
    token = secrets.token_urlsafe(32)
    grant = ExternalMCPGrant.objects.create(owner=user, name=name,
        digest=hashlib.sha256(token.encode("ascii")).hexdigest(),
        tools=tools, expires_at=None if days is None else timezone.now() + timedelta(days=days))
    if api_url or api_token or api_model:
        from .external_agent_access import save_connection
        save_connection(user, grant.pk, api_url, api_token, api_model, api_kind)
    return token


@transaction.atomic
def update_permissions(user, grant_id, tools):
    if not user.is_active or not user.is_superuser:
        raise PermissionDenied
    from mysite.external_mcp import _enabled
    if not _enabled():
        raise PermissionDenied
    grant = ExternalMCPGrant.objects.select_for_update().filter(
        pk=grant_id, owner=user, revoked_at__isnull=True).first()
    if grant is None or (grant.expires_at is not None and grant.expires_at <= timezone.now()):
        raise PermissionDenied
    grant.tools = _validated_tools(user, tools)
    grant.save(update_fields=["tools"])


def revoke_grant(user, grant_id):
    if not user.is_active or not user.is_superuser:
        raise PermissionDenied
    ExternalMCPGrant.objects.filter(pk=grant_id, owner=user, revoked_at__isnull=True).update(revoked_at=timezone.now())
