"""Explicit one-time publication of the agreed first skill; no edits of existing drafts."""
from django.db import transaction
from .assistant_initial_settings import PROD_AGENT_URL
from .assistant_center import SHEET_NAME, SHEET_WHEN, SHEET_RULES
from .models import AssistantProfile, AssistantSkill, ExternalAgentConnection
from .external_agent_access import _active_grants
from . import timeweb_management


def publish_first_skill():
    from mysite.external_mcp import _enabled, public_host
    if not _enabled() or public_host() != "admin.psodin.ru":
        return "skipped: not PROD"
    with transaction.atomic():
        connection = ExternalAgentConnection.objects.select_related("owner").filter(grant_id=1, grant__name="Timeweb Luna", grant__in=_active_grants(), base_url__in=[PROD_AGENT_URL, PROD_AGENT_URL + "/chat/completions"]).first()
        if connection is None or connection.owner_id != connection.grant.owner_id:
            return "skipped: exact integration not found"
        # Same lock order as the UI, and no overwrite of any pre-existing draft.
        from .models import ExternalMCPGrant
        ExternalMCPGrant.objects.select_for_update().get(pk=connection.grant_id)
        profile = AssistantProfile.objects.filter(grant_id=connection.grant_id).first()
        if profile is None:
            return "skipped: owner profile missing"
        if profile.skills.exists():
            return "skipped: existing skills preserved"
        skill = AssistantSkill.objects.create(profile=profile, name=SHEET_NAME, when_to_use=SHEET_WHEN, instruction=SHEET_RULES)
        try:
            if not profile.management_agent_id:
                timeweb_management.save_management(profile, connection.base_url)
            timeweb_management.publish(profile, skill, connection.base_url)
        except timeweb_management.ManagementError as exc:
            # Preserve the draft, remote ID and any uncertainty. No retry.
            return "draft retained: " + str(exc)
        return "published and verified: native skill enabled, version " + str(skill.remote_version)
