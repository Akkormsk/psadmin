"""Browser-managed, TEST-only external grants. ACTION pilot is explicit opt-in."""
import hashlib
import secrets
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import ExternalMCPGrant
from tenders.business_registry import available_resources, published_business_actions, tool_name

PILOT_CALCULATE = "action_calculator_sheet_calculate"
PILOT_CASH_CREATE = "action_cash_transaction_create"
PILOT_ACTIONS = frozenset({PILOT_CALCULATE, PILOT_CASH_CREATE})


def read_options(user):
    return sorted(
        [(tool_name("read:" + r["id"]), r["name"]) for r in available_resources(user)],
        key=lambda item: item[1],
    )


def action_options(user):
    return sorted([(tool_name("action:" + t["id"]), t["name"])
                   for t in published_business_actions(user)
                   if tool_name("action:" + t["id"]) in PILOT_ACTIONS], key=lambda item: item[1])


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
