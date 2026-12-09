"""Display-only aggregation of stored native receipts; never imports an agent."""
from decimal import Decimal


USAGE_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens",
                "cache_write_tokens", "reasoning_tokens", "api_call_count")


def _number(value):
    return value if type(value) is int and value >= 0 else None


def dialogue_usage(messages):
    """Sum only known, response-scoped estimates. Missing data stays unknown."""
    external = [m.get("data", {}).get("external_usage") or m.get("data", {}).get("timeweb_usage") for m in messages]
    external = [r for r in external if isinstance(r, dict)]
    if external:
        totals = {}
        for field in (*USAGE_FIELDS, "duration_ms"):
            values = [_number(r.get(field)) for r in external]
            totals[field] = sum(values) if all(v is not None for v in values) else None
        return dict(totals, engine="external", turns=len(external), actual_rub=None, billing_status="unreconciled")
    rows = [m.get("data", {}).get("hermes_usage") for m in messages]
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return None
    totals = {}
    for field in (*USAGE_FIELDS, "tool_calls"):
        values = [_number(r.get(field)) for r in rows]
        totals[field] = sum(values) if all(v is not None for v in values) else None
    estimates = [r.get("ordinary_tariff_estimate_rub") for r in rows]
    known = [Decimal(v) for v in estimates if isinstance(v, str)]
    totals.update(turns=len(rows), priced_turns=len(known),
                  ordinary_tariff_estimate_rub=str(sum(known)) if len(known) == len(rows) else None,
                  known_estimate_rub=str(sum(known)) if known else None,
                  actual_rub=None, billing_status="unreconciled")
    return totals

