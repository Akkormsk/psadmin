"""Optional diagnostic correlation for managed external MCP; never grants access."""
import re

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import ExternalMCPGrant
from tenders.external_action_pilot import REF_FIELD, TURN_TTL, turn_digest
from tenders.models import OwnerInteraction


def verified_conversation_id(digest, ref):
    if not isinstance(ref, str) or not re.fullmatch(r"[0-9a-f]{32}", ref):
        return None
    grant = ExternalMCPGrant.objects.filter(digest=digest, revoked_at__isnull=True,
        owner__is_active=True, owner__is_superuser=True).first()
    if not grant or (grant.expires_at is not None and grant.expires_at <= timezone.now()):
        return None
    matches = list(OwnerInteraction.objects.filter(
        status="open", engine_key=f"external:{grant.pk}", context__kind="assistant_conversation",
        context__owner_id=grant.owner_id, context__integration_id=grant.pk,
        context__external_turn="running", context__external_turn_ref_digest=turn_digest(ref))[:2])
    if len(matches) != 1:
        return None
    try:
        started = parse_datetime(matches[0].context.get("external_turn_started_at", ""))
    except (TypeError, ValueError):
        return None
    if started is None or timezone.is_naive(started):
        return None
    if not timezone.now() - TURN_TTL <= started <= timezone.now():
        return None
    return matches[0].pk


class JournalBridge:
    """Expose an optional reference for READ/calculation without changing its semantics.

    Required ACTION references remain enforced by the original bridge.
    References are never forwarded to ordinary business functions.
    """
    def __init__(self, bridge):
        self.bridge = bridge
        self.all_resources = bridge.all_resources

    def list_tools(self):
        items = self.bridge.list_tools()
        for item in items:
            schema = item["input_schema"]
            if REF_FIELD not in schema["properties"]:
                schema["properties"][REF_FIELD] = {
                    "type": "string", "pattern": "^[0-9a-f]{32}$",
                    "description": "Если текущий ход PSADMIN содержит psadmin_turn_ref, передайте точное значение для журнала. Не придумывайте его.",
                }
        return items

    def call_tool(self, name, arguments):
        if not isinstance(arguments, dict) or REF_FIELD not in arguments:
            return self.bridge.call_tool(name, arguments)
        from tenders.external_action_pilot import ExternalActionBridge
        from .mcp_access import external_action_catalogue
        if isinstance(self.bridge, ExternalActionBridge):
            actions = external_action_catalogue(self.bridge._actor())
            if name == "action_status" or (name in actions and not actions[name]["mcp_direct_read"]):
                return self.bridge.call_tool(name, arguments)
        return self.bridge.call_tool(name, {key: value for key, value in arguments.items() if key != REF_FIELD})
