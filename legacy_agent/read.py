"""Legacy's complete-result cache; deterministic database READ stays in PSADMIN."""
import json
from django.core.exceptions import ValidationError
from tenders import business_read as _business
from tenders.business_read import *
from tenders.business_read import _path, _json_safe_value, _query_summary, _value, _with_display


def __getattr__(name):
    return getattr(_business, name)


def _cache_filter(value, operation, expected):
    if operation == "isnull":
        return (value is None) is expected
    if operation == "in":
        return value in expected
    if operation == "eq":
        return value == expected
    if value is None:
        return False
    if operation == "contains":
        return str(expected).lower() in str(value).lower()
    return {"gte": value >= expected, "gt": value > expected, "lte": value <= expected, "lt": value < expected}[operation]


def reuse_result(user, plan, cached):
    """Reuse a complete, same-conversation READ result without touching ORM."""
    validated = validate_plan(user, plan)
    # Computed presentation may depend on fields absent from the cached rows.
    if any(item["kind"] == "computed" for item in validated["selected"]):
        return None
    if not isinstance(cached, dict) or cached.get("entity") != validated["entity"]:
        return None
    if cached.get("total_count") != cached.get("returned_count") or cached.get("grouped"):
        return None
    old_query = cached.get("query") if isinstance(cached.get("query"), dict) else {}
    if old_query.get("view") != validated["view"] or old_query.get("search") != validated["search"]:
        return None
    old_filters = {json.dumps(item, ensure_ascii=False, sort_keys=True, default=str) for item in old_query.get("filters", [])}
    new_filters = {
        json.dumps({"field": item["field"], "op": item["op"], "value": _json_safe_value(item["value"])}, ensure_ascii=False, sort_keys=True, default=str)
        for item in validated["filters"]
    }
    if not old_filters <= new_filters or old_query.get("order_by") != _query_summary(validated)["order_by"]:
        return None
    required = set(validated["selected_names"])
    required.update(item["field"] for item in validated["filters"])
    required.update(descriptor["name"] for _key, _op, descriptor in validated["aggregate_specs"])
    if not all(required <= set(record) for record in cached.get("records", [])):
        return None
    rows = []
    for record in cached.get("records", []):
        try:
            if all(_cache_filter(
                _path(validated["model"], validated["fields"], item["field"])["field"].to_python(record[item["field"]]),
                item["op"], item["value"],
            ) for item in validated["filters"]):
                rows.append(record)
        except (KeyError, TypeError, ValueError, ValidationError):
            return None
    aggregates = {}
    for key, operation, descriptor in validated["aggregate_specs"]:
        values = [descriptor["field"].to_python(row[descriptor["name"]]) for row in rows if row.get(descriptor["name"]) is not None]
        if operation == "count":
            aggregates[key] = len(values)
        elif operation == "sum":
            aggregates[key] = _value(sum(values)) if values else None
        elif operation == "avg":
            aggregates[key] = _value(sum(values) / len(values)) if values else None
        elif operation == "min":
            aggregates[key] = _value(min(values)) if values else None
        elif operation == "max":
            aggregates[key] = _value(max(values)) if values else None
    records = [{name: row.get(name) for name in validated["selected_names"]} for row in rows[:validated["limit"]]]
    return _with_display({
        "entity": validated["entity"], "query": _query_summary(validated), "total_count": len(rows),
        "returned_count": len(records), "aggregates": aggregates, "records": records,
        "sources": [{"entity": validated["entity"], "id": row["id"]} for row in records if row.get("id") is not None],
        "source_scope": "cached complete result",
    }, validated["model"], validated["fields"])


