"""Versioned execution snapshot. Used by the creation service and migration 0069.

Read tender evidence only; all editable execution rows belong to a new Task.
Keep this version stable for historical migration replay.
"""
from copy import deepcopy


def _active_sources(tender):
    rows = list(tender.v2_source_items.all().order_by("source_key", "pk"))
    by_id = {row.pk: row for row in rows}
    replaced = set()
    for row in rows:
        if not row.is_active or row.source_type not in {"document_enrichment", "document_extraction"}:
            continue
        parent, seen = row.parent_id, {row.pk}
        while parent in by_id and parent not in seen:
            replaced.add(parent)
            seen.add(parent)
            parent = by_id[parent].parent_id
    return [row for row in rows if row.is_active and row.pk not in replaced
            and row.source_type not in {"document_component", "document_proposal"}]


def _requirement_rows(*requirements):
    result, seen = [], set()
    for requirement in requirements:
        if not isinstance(requirement, dict):
            continue
        values = requirement.get("characteristics", [])
        if not isinstance(values, list):
            values = []
        document = requirement.get("document_requirements", {})
        if isinstance(document, dict):
            values = [*values, *({"name": name, "value": value} for name, value in document.items())]
        for row in values:
            if not isinstance(row, dict):
                continue
            name = row.get("name") or row.get("characteristicName")
            value = row.get("value")
            if value in (None, "", [], {}):
                value = row.get("characteristicValue")
            if not name or value in (None, "", [], {}):
                continue
            key = (str(name), str(value))
            if key not in seen:
                seen.add(key)
                result.append({"name": str(name), "value": deepcopy(value)})
    return result


def _source_requirements(source):
    rows, seen = [], set()
    while source is not None and source.pk not in seen:
        seen.add(source.pk)
        rows.append(source.requirements)
        source = source.parent
    return rows


def _latest_plans(item):
    # Use the latest accepted plan for each shared/component scope. Never
    # silently fall back to an older revision if the newest is not usable.
    plans = {}
    for plan in item.route_plans.select_related("component").order_by("-pk"):
        plans.setdefault((plan.scope, plan.component_id), plan)
    return [plan for plan in sorted(plans.values(), key=lambda p: (
        p.component.sort_order if p.component_id else -1, p.pk))
        if plan.status in {"planned", "ready", "needs_review"}
        and (not plan.component_id or plan.component.status == "active")]


def _create_item(registry, using, task, *, key, name, position, quantity=None,
                 unit="", description="", requirements=None, source_requirements=(),
                 plans=(), components=(), provenance=None):
    Item = registry.get_model("tenders", "TenderCommercialItem")
    Plan = registry.get_model("tenders", "ComponentRoutePlan")
    Step = registry.get_model("tenders", "ComponentOperationStep")
    Check = registry.get_model("tenders", "WorkCheckpoint")
    requirements = deepcopy(requirements or {})
    if not isinstance(requirements, dict):
        requirements = {}
    rows = _requirement_rows(requirements, *source_requirements)
    if rows:
        requirements["characteristics"] = rows
    evidence = dict(provenance or {})
    evidence["source_requirements"] = deepcopy(list(source_requirements))
    evidence["components"] = deepcopy(list(components))
    item = Item.objects.using(using).create(
        task_id=task.pk, source_key=key, display_name=name or "Позиция без названия",
        description=description or "", position=position, quantity=quantity,
        unit=unit or "", requirements=requirements, provenance={"execution_snapshot": evidence},
    )
    planned = [(plan, step) for plan in plans
               for step in plan.steps.exclude(status="superseded").select_related("process").order_by("position", "pk")]
    if not planned:
        return item
    # The current task editor has one editable route per product. Flatten
    # component routes in their display order, retain their original identities
    # and labels; the owner can reorder the execution stages independently.
    route = Plan.objects.using(using).create(
        commercial_item_id=item.pk, scope="shared", status="planned",
        metadata={"execution_snapshot": {"source_plan_ids": [p.pk for p in plans]}},
    )
    multi = len({plan.pk for plan, _ in planned}) > 1
    for index, (plan, step) in enumerate(planned):
        label = step.manual_name or (step.process.name if step.process_id else "")
        if not label:
            continue
        if multi and plan.component_id:
            label = f"{plan.component.name}: {label}"
        clone = Step.objects.using(using).create(
            route_plan_id=route.pk, manual_name=label[:300], position=index,
            details={"source_step_id": step.pk, "source_plan_id": plan.pk,
                     "source_details": deepcopy(step.details), "source_status": plan.status},
            status="planned",
        )
        checks = list(step.checkpoints.order_by("position", "pk"))
        for check_index, check in enumerate(checks):
            Check.objects.using(using).create(step_id=clone.pk, name=check.name,
                required=check.required, position=check_index)
        if not any(check.required for check in checks):
            Check.objects.using(using).create(step_id=clone.pk, name="Этап выполнен",
                required=True, position=len(checks))
    return item


def create_execution_task(registry, using, tender):
    """Create a self-contained, editable execution task from saved facts only."""
    Task = registry.get_model("tenders", "Task")
    task = Task.objects.using(using).create(
        name=(tender.title or tender.object_info or tender.purchase_number).strip()[:300] or tender.purchase_number,
        description="",
    )
    sources = _active_sources(tender)
    all_goods = list(tender.v2_commercial_items.prefetch_related("source_items", "components")
                     .order_by("position", "pk"))
    goods = [good for good in all_goods if good.status == "active"
             and not (good.provenance or {}).get("draft")]
    # Manually edited goods override their linked evidence, including explicit
    # archival. Accepted document extraction replaces pre-extraction goods.
    managed = [good for good in all_goods if (good.provenance or {}).get("card_edit") is not None]
    covered = {source.pk for good in managed for source in good.source_items.all()}
    has_document_extraction = any(source.source_type == "document_extraction" for source in sources)
    if has_document_extraction:
        goods = [good for good in goods if good in managed]
    # Match the accepted product presentation: a complete active working set
    # replaces the raw source list unless document extraction supersedes it.
    use_source_rows = has_document_extraction or not goods
    position = 0
    for good in goods:
        linked = list(good.source_items.all())
        covered.update(source.pk for source in linked)
        components = [{"name": component.name,
                       "quantity_per_parent": str(component.quantity_per_parent) if component.quantity_per_parent is not None else None,
                       "unit": component.unit, "description": component.description,
                       "requirements": component.requirements}
                      for component in good.components.all() if component.status == "active"]
        source_requirements = [row for source in linked for row in _source_requirements(source)]
        _create_item(registry, using, task, key=f"tender-good:{good.pk}", name=good.display_name,
            position=position, quantity=good.quantity, unit=good.unit, description=good.description,
            requirements=good.requirements, source_requirements=source_requirements,
            plans=_latest_plans(good), components=components, provenance={"commercial_item_id": good.pk})
        position += 1
    for source in sources if use_source_rows else ():
        if source.pk in covered:
            continue
        # Routes can have been prepared against a draft/source-linked product.
        plans = []
        for good in all_goods:
            if good.status not in {"active", "draft"}:
                continue
            plans.extend(plan for plan in _latest_plans(good)
                         if plan.component_id and plan.component.source_item_id == source.pk)
        _create_item(registry, using, task, key=f"tender-source:{source.pk}", name=source.original_text,
            position=position, quantity=source.quantity, unit=source.unit,
            requirements=source.requirements, source_requirements=_source_requirements(source),
            plans=plans, provenance={"source_item_id": source.pk})
        position += 1
    if not position and not sources and not managed and not goods:
        estimate = tender.selected_estimate or tender.estimates.order_by("-updated_at", "-pk").first()
        if estimate:
            lines = estimate.lines.order_by("sort_order", "pk")
            # The frozen migration also calls this function before the flag exists.
            if hasattr(lines.model, "is_active"):
                lines = lines.filter(is_active=True)
            for index, line in enumerate(lines):
                _create_item(registry, using, task, key=f"tender-line:{line.pk}",
                    name=line.name, position=index, quantity=line.quantity,
                    description=line.comment, requirements=line.requirements,
                    provenance={"estimate_line_id": line.pk})
    return task
