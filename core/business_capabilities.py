"""Explicit exclusions for account-only browser operations."""
from tenders.business_registry import register_capability_exclusion


register_capability_exclusion("core.avatar.optimize_avatar", "Binary account avatar upload requires the authenticated browser form.")
register_capability_exclusion("core.avatar.optimize_background", "Binary account background upload requires the authenticated browser form.")

register_capability_exclusion("core.mcp_access.issue_grant", "Security credential issuance is restricted to the authenticated administrator browser; never delegated to an assistant.")
register_capability_exclusion("core.mcp_access.revoke_grant", "Security credential revocation is restricted to the authenticated administrator browser.")

register_capability_exclusion("core.timeweb_access.save_connection", "External agent credential configuration requires the authenticated administrator browser and is never delegated.")
register_capability_exclusion("core.timeweb_access.remove_connection", "External agent credential removal is restricted to the authenticated administrator browser.")
