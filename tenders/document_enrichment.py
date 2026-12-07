"""Generic document enrichment helpers; no tender or product-specific rules."""
from __future__ import annotations
from html.parser import HTMLParser
import re
class _TableParser(HTMLParser):
    def __init__(self, *, cell_limit=1000, expand=True):
        super().__init__()
        self.cell_limit = cell_limit
        self.expand = expand
        self.tables, self.table, self.row, self.cell, self.attrs = [], None, None, None, {}
    def handle_starttag(self, tag, attrs):
        if tag == "table": self.table = []
        elif tag == "tr" and self.table is not None: self.row = []
        elif tag in {"td", "th"} and self.row is not None: self.cell, self.attrs = [], dict(attrs)
    def handle_data(self, data):
        if self.cell is not None: self.cell.append(data)
    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None:
            text = re.sub(r"\s+", " ", "".join(self.cell)).strip()
            self.row.append({"text": text[:self.cell_limit] if self.cell_limit else text, "rowspan": max(1, int(self.attrs.get("rowspan", 1) or 1)), "colspan": max(1, int(self.attrs.get("colspan", 1) or 1))}); self.cell = None
        elif tag == "tr" and self.row is not None: self.table.append(self.row); self.row = None
        elif tag == "table" and self.table is not None: self.tables.append(expand_table(self.table) if self.expand else self.table); self.table = None
def expand_table(rows):
    """Expand row/col spans without flattening product-row relationships."""
    spans, result = {}, []
    for source in rows:
        row, column, cells = [], 0, iter(source); pending = next(cells, None)
        while pending is not None or any(position >= column for position in spans):
            if column in spans:
                text, remaining = spans[column]; row.append(text)
                if remaining == 1: del spans[column]
                else: spans[column] = (text, remaining - 1)
                column += 1; continue
            text, colspan, rowspan = pending["text"], pending["colspan"], pending["rowspan"]
            row.extend([text] * colspan)
            if rowspan > 1:
                for offset in range(colspan): spans[column + offset] = (text, rowspan - 1)
            column += colspan; pending = next(cells, None)
        if any(row): result.append(row)
    return result
def document_table_payload(html, *, table_limit=12, cell_limit=1000, expand=True):
    parser = _TableParser(cell_limit=cell_limit, expand=expand); parser.feed(html or "")
    tables = parser.tables[:table_limit] if table_limit else parser.tables
    if not expand:
        compact = []
        for rows in tables:
            packed = []
            for row in rows:
                cells = [cell['text'] if cell['rowspan'] == cell['colspan'] == 1 else {key: value for key, value in cell.items() if key == 'text' or value != 1} for cell in row]
                while cells and cells[-1] == '':
                    cells.pop()
                packed.append(cells)
            while packed and not packed[-1]:
                packed.pop()
            if packed:
                compact.append({'rows': packed})
        return compact
    return [{"rows": rows} for rows in tables if rows]


def component_total_quantity(parent_quantity, quantity_per_parent):
    """One quantity rule for staging and accepting documented aggregate contents."""
    from decimal import Decimal, InvalidOperation

    if parent_quantity is None or quantity_per_parent is None:
        return None
    try:
        parent, per_parent = Decimal(str(parent_quantity)), Decimal(str(quantity_per_parent))
        if not parent.is_finite() or not per_parent.is_finite() or parent <= 0 or per_parent <= 0:
            raise ValueError("Количество должно быть положительным числом")
        total = parent * per_parent
        if total != total.quantize(Decimal("0.01")):
            raise ValueError("Количество требует большей точности; уточните единицу измерения")
        return total
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Не удалось определить количество компонента") from exc


def is_item_enrichment(item):
    return item.source_type == "document_enrichment" or (item.metadata or {}).get("relationship") == "enrich"


def source_revisions(item):
    """Evidence versions of exactly one product. Never cross a set membership edge."""
    pending, result = [item], {}
    tender_id = item.tender_id if item is not None else None
    while pending:
        row = pending.pop()
        if row is None or row.pk in result:
            continue
        if row.tender_id != tender_id:
            raise ValueError('Редакция источника принадлежит другому тендеру.')
        result[row.pk] = row
        if row.supersedes_id:
            pending.append(row.supersedes)
        if is_item_enrichment(row) and row.parent_id:
            pending.append(row.parent)
    return result


def notification_origin(item, *, same_item=False):
    seen = set()
    while item is not None and item.pk not in seen:
        seen.add(item.pk)
        if item.source_type == "notification":
            return item
        if same_item and not is_item_enrichment(item):
            return None
        item = item.parent if item.parent_id else None
    return None


def project_source_fact(original, name, value, *, source_item_id, reference, aliases=None):
    """Resolve an unchanged property inside an existing structured source fact."""
    from copy import deepcopy
    import unicodedata

    def normalized(item):
        text = unicodedata.normalize('NFKC', str(item)).casefold()
        return ' '.join(text.split())

    from .requirement_values import equivalent, unit_from_label
    if equivalent(original.get('value'), value, unit=unit_from_label(original.get('name')), aliases=aliases):
        return [deepcopy(original)]
    if not isinstance(original.get('value'), dict):
        return []

    def leaves(node, path=()):
        if isinstance(node, dict):
            for key, child in node.items():
                yield from leaves(child, path + (key,))
        else:
            yield path, node

    def label(item):
        return re.sub(r'[\W_]+', ' ', normalized(item)).strip()

    candidates = list(leaves(original['value']))
    named = [(path, item) for path, item in candidates if label(name) in {
        label(path[-1]), label(' '.join(map(str, path))),
        label(str(original.get('name', '')) + ' ' + ' '.join(map(str, path)))}]
    if not named:
        target = ' ' + label(name) + ' '
        named = [(path, item) for path, item in candidates
                 if len(words := label(path[-1]).split()) >= 2
                 and (' ' + ' '.join(words[:2]) + ' ') in target]
    matched = [(path, item) for path, item in (named or candidates) if equivalent(item, value, unit=unit_from_label(path[-1]), aliases=aliases)]
    # Do not turn a wrong property/value pair into a reference to another field.
    if not matched or (not named and len(matched) != 1):
        return []

    def project(source, path):
        node = source.get('value')
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return None
            node = node[key]
        projected = deepcopy(source)
        projected.update(name=' · '.join(map(str, path)), value=deepcopy(node))
        children = [item for child in source.get('source_facts', [])
                    if (item := project(child, path)) is not None]
        if children:
            projected['source_facts'] = children
            sources = {item.get('source') or 'notification' for item in children}
            projected['source'] = 'combined' if 'combined' in sources or {'notification', 'document'} <= sources else next(iter(sources))
        proof = projected['provenance'] = deepcopy(projected.get('provenance') or {})
        proof.update(source_item_id=source_item_id, baseline_ref=reference,
                     field_path=[str(original.get('name') or ''), *map(str, path)])
        location = ' → '.join(proof['field_path'])
        proof['page_or_section'] = ' · '.join(filter(None, [proof.get('page_or_section'), location]))
        return projected

    return [project(original, path) for path, _ in matched]


def merge_item_requirements(baseline, additions, *, provenance=None):
    """Keep baseline facts; append new evidence, deduplicate facts and expose conflicts."""
    from copy import deepcopy
    import json

    if isinstance(additions, dict) and additions.get("reconciled") is True:
        return reconcile_item_requirements(baseline, additions, provenance=provenance)

    def rows(requirements):
        if not isinstance(requirements, dict):
            return []
        result = list(requirements.get("characteristics") or [])
        result.extend({"name": name, "value": value} for name, value in requirements.items()
                      if name not in {"characteristics", "document_requirements", "field_provenance", "reconciled", "compiled_reconciliation", "omitted_facts", "reconciliation_error"})
        if isinstance(requirements.get("document_requirements"), dict):
            result.extend(rows(requirements["document_requirements"]))
        return result

    merged = deepcopy(baseline) if isinstance(baseline, dict) else {}
    merged.pop("reconciled", None); merged.pop("compiled_reconciliation", None)
    from .requirement_values import fact_identity, fact_attribute, _unit_aliases
    aliases = _unit_aliases()
    facts, seen = [], {}
    for requirements, default_source in ((baseline, "notification"), (additions, "document")):
        for raw in rows(requirements):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or raw.get("characteristicName") or "").strip()
            value = raw.get("value") if raw.get("value") not in (None, "") else raw.get("characteristicValue")
            if not name or value in (None, "", [], {}):
                continue
            fact = {**deepcopy(raw), "name": name, "value": value, "source": (raw.get("source") or "notification") if default_source == "notification" else "document"}
            if default_source == "document" and provenance:
                fact["provenance"] = deepcopy(provenance)
            key = fact_identity(fact, aliases=aliases)
            if key in seen:
                # Keep the literal first value, plus independently supplied evidence.
                prior = seen[key]
                if prior.get('value') != fact.get('value') or prior.get('provenance') != fact.get('provenance'):
                    def originals(entry):
                        return entry.get('source_facts') or [{k: deepcopy(v) for k, v in entry.items() if k != 'source_facts'}]
                    original = originals(prior)
                    for candidate in originals(fact):
                        if candidate not in original:
                            original.append(candidate)
                    prior['source_facts'] = original
                continue
            for prior in facts:
                if fact_attribute(prior, aliases=aliases) == key[:2]:
                    prior["conflict"] = fact["conflict"] = True
            facts.append(fact); seen[key] = fact
    merged["characteristics"] = facts
    return merged


def effective_item_requirements(item, *, strict=False):
    chain, seen = [], set()
    while item is not None and item.pk not in seen:
        seen.add(item.pk); chain.append(item)
        if not is_item_enrichment(item) or not item.parent_id:
            break
        item = item.parent
    requirements = {}
    for source in reversed(chain):
        if not requirements and source.source_type == "notification":
            requirements = merge_item_requirements(source.requirements, {})
        else:
            try:
                requirements = merge_item_requirements(requirements, source.requirements, provenance=source.provenance)
            except ValueError as exc:
                if strict:
                    raise
                from copy import deepcopy
                fallback = deepcopy(source.requirements or {})
                fallback.pop("reconciled", None); fallback.pop("compiled_reconciliation", None)
                requirements = merge_item_requirements(requirements, fallback, provenance=source.provenance)
                requirements["reconciliation_error"] = str(exc)
    return requirements


def notification_quote_source(item):
    origin = notification_origin(item, same_item=True)
    if origin is None:
        return None
    unit = lambda value: str(value or "").strip().casefold().rstrip(".")
    if item.quantity is not None and item.quantity != origin.quantity:
        return None
    if item.unit and unit(item.unit) != unit(origin.unit):
        return None
    return origin


def reconcile_item_requirements(baseline, proposal, *, provenance=None):
    """Validate model fact references; retain every input fact in the review trail."""
    from copy import deepcopy
    import json

    base = baseline.get("characteristics", []) if isinstance(baseline, dict) else []
    def key(fact):
        return (str(fact.get("name", "")).strip(), json.dumps(fact.get("value"), ensure_ascii=False, sort_keys=True, default=str, allow_nan=False))
    def origin(facts):
        sources = {fact.get("source", "notification") for fact in facts}
        return "combined" if "combined" in sources or {"notification", "document"} <= sources else "notification" if sources == {"notification"} else "document"

    result = deepcopy(proposal)
    rows = result.get("characteristics")
    if not isinstance(rows, list):
        raise ValueError("Не передан итоговый перечень характеристик")
    if result.get("compiled_reconciliation"):
        represented = [fact for row in rows + result.get("omitted_facts", []) for fact in row.get("source_facts", [])]
        if not {key(fact) for fact in base} <= {key(fact) for fact in represented}:
            raise ValueError("Исходные факты изменились или не учтены в объединении")
        return result
    keep_refs = result.pop("keep_refs", [])
    if not isinstance(keep_refs, list):
        raise ValueError("Некорректный перечень сохраняемых исходных фактов")
    rows = [{"resolution": "keep", "baseline_refs": [index]} for index in keep_refs] + rows
    covered, output, omitted = set(), [], []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Некорректная характеристика")
        refs = row.get("baseline_refs")
        mode = row.get("resolution")
        if not isinstance(refs, list) or any(type(index) is not int or not 0 <= index < len(base) for index in refs) or len(refs) != len(set(refs)) or covered.intersection(refs):
            raise ValueError("Некорректные или повторные ссылки на исходные факты")
        if mode not in {"keep", "merge", "conflict", "new", "omit"}:
            raise ValueError("Не указано решение по характеристике")
        if (mode == "new" and refs) or (mode in {"keep", "omit"} and not refs):
            title = str(row.get("name") or "Характеристика")[:100]
            detail = "новая характеристика ошибочно ссылается на исходные факты" if mode == "new" else "для сохранения или исключения не указан исходный факт"
            raise ValueError(f"{title}: {detail}")
        facts = [deepcopy(base[index]) for index in refs]
        # Populated only by the source validator, never copied from model output.
        facts.extend(deepcopy(row.get("_verified_source_facts") or []))
        reason = str(row.get("reason") or "").strip()
        if mode in {"merge", "conflict", "omit"} and not reason:
            raise ValueError("Для объединения, расхождения или исключения нужно объяснение")
        covered.update(refs)
        if mode == "omit":
            omitted.append({"reason": reason, "source_facts": facts})
            continue
        name, value = str(row.get("name") or "").strip(), row.get("value")
        if mode == "keep" and len(facts) == 1:
            name = name or facts[0]["name"]
            value = row.get("value", facts[0]["value"])
        if not name or value in (None, "", [], {}):
            raise ValueError("Итоговая характеристика не может быть пустой")
        if mode == "keep":
            from .requirement_values import equivalent, unit_from_label
            if len(facts) != 1 or (not row.get("_verified_label") and name != facts[0]["name"]) or not equivalent(value, facts[0]["value"], unit=unit_from_label(facts[0]["name"])):
                raise ValueError("Сохранённый факт должен совпадать с исходным")
            final = deepcopy(facts[0])
            if row.get("_verified_label"):
                final["name"] = name
        else:
            fact_provenance = row.get("_source_provenance") or provenance or {}
            document_facts = row.get("document_facts") or []
            if not isinstance(document_facts, list):
                raise ValueError("Некорректные ссылки на документы")
            if mode == "new" and len({key({"name": name, "value": fact.get("value")}) for fact in document_facts}) > 1:
                raise ValueError("Для сведения нескольких источников нужно объяснение")
            for document_fact in document_facts:
                if not isinstance(document_fact, dict) or document_fact.get("value") in (None, "", [], {}):
                    raise ValueError("Не указан факт из документа")
                facts.append({"name": name, "value": document_fact["value"], "source": "document", "provenance": deepcopy(document_fact.get("_source_provenance") or provenance or {})})
            document_value = row.get("document_value")
            if document_value not in (None, "", [], {}):
                facts.append({"name": name, "value": document_value, "source": "document", "provenance": deepcopy(fact_provenance)})
            if mode == "new" and not facts and not document_facts and document_value in (None, "", [], {}):
                facts.append({"name": name, "value": value, "source": "document", "provenance": deepcopy(fact_provenance)})
            if mode == "merge" and len(facts) < 2:
                raise ValueError("Для объединения нужны исходные сведения или дополнение из документа")
            if mode == "conflict" and len({key(fact) for fact in facts}) < 2:
                raise ValueError("Для расхождения нужны разные исходные значения")
            final = {"name": name, "value": value, "source": origin(facts), "conflict": mode == "conflict", "provenance": deepcopy(fact_provenance)}
        scope = row.get("scope", final.get("scope", "product"))
        if scope not in {"product", "completeness"}:
            raise ValueError("Неизвестная область характеристики")
        if scope == "completeness":
            final["scope"] = scope
        final.update(source_facts=facts, reason=reason)
        output.append(final)
    # A document may only add a few details. Silence never removes known facts.
    for index, fact in enumerate(base):
        if index not in covered:
            retained = deepcopy(fact)
            retained.setdefault('source', 'notification')
            retained.setdefault('source_facts', [deepcopy(fact)])
            output.append(retained)
    from .requirement_values import fact_identity, fact_attribute, _unit_aliases
    aliases = _unit_aliases()
    unique, values = {}, {}
    for fact in output:
        semantic = fact_identity(fact, aliases=aliases)
        attribute = fact_attribute(fact, aliases=aliases)
        if result.get('additive_sources'):
            attribute = semantic
        if attribute not in unique:
            unique[attribute] = fact
            values[attribute] = {semantic: fact["value"]}
            continue
        prior = unique[attribute]
        prior["source_facts"].extend(entry for entry in fact["source_facts"] if entry not in prior["source_facts"])
        prior["source"] = origin(prior["source_facts"])
        if semantic not in values[attribute]:
            values[attribute][semantic] = fact["value"]
            prior["value"] = "; ".join(str(value) for value in values[attribute].values())
            prior["conflict"] = True
        prior["conflict"] = prior.get("conflict", False) or fact.get("conflict", False)
    result.update(characteristics=list(unique.values()), omitted_facts=omitted, compiled_reconciliation=True)
    return result


def characteristic_display(row, *, documents=None):
    """Original rows stay black; added or changed rows are blue in templates."""
    value = str(row.get("value") if row.get("value") is not None else "")
    facts, identities = [], set()
    def collect(fact):
        if fact.get("source_facts"):
            for nested in fact["source_facts"]:
                collect(nested)
        else:
            identity = (str(fact.get("name")), str(fact.get("value")), str(fact.get("source")), str((fact.get("provenance") or {}).get("document_url")))
            if identity not in identities:
                identities.add(identity); facts.append(fact)
    for fact in row.get("source_facts") or []:
        collect(fact)
    facts = [{**fact, "document": (documents or {}).get((fact.get("provenance") or {}).get("document_url"))} for fact in facts]
    name = str(row.get("name") or row.get("characteristicName") or "")
    original_facts = [fact for fact in facts if fact.get("source") == "notification"]
    unchanged = row.get("source") == "notification" or any(" ".join(str(fact.get("value") if fact.get("value") is not None else "").casefold().split()) == " ".join(value.casefold().split()) for fact in original_facts)
    changed = not unchanged
    parts = [{"text": value, "added": changed}]
    removed_text = ""
    return {"name": row.get("name") or row.get("characteristicName") or "", "value": value,
            "scope": row.get("scope", "product"), "source": row.get("source"), "conflict": row.get("conflict", False), "parts": parts, "name_added": changed,
            "removed_text": removed_text, "source_facts": facts, "reason": row.get("reason", ""), "show_sources": bool(facts) and (row.get("source") != "notification" or bool(row.get("conflict")))}


def item_name_parts(item):
    origin = notification_origin(item, same_item=True)
    original = [{"name": "", "value": origin.original_text, "source": "notification"}] if origin else []
    return characteristic_display({"value": item.original_text, "source": "notification" if item.source_type == "notification" else "combined" if origin else "document", "source_facts": original})["parts"]


def document_proposal_changes(item):
    """Compare usable proposed data, ignoring citations and model explanations."""
    if item.parent_id is None:
        return {"structural": True, "rows": [], "removed": [], "name": True, "quantity": True, "unit": True}
    parent = item.parent
    metadata = item.metadata or {}
    normalize = lambda value: " ".join(str(value if value is not None else "").split()).casefold()
    original_parent = parent
    if metadata.get('relationship') == 'component' and metadata.get('replaces_source_ids'):
        from .models import TenderSourceItem
        accepted_id = metadata.get('accepted_source_item_id')
        previous = (TenderSourceItem.objects.filter(pk=accepted_id,
            pk__in=metadata['replaces_source_ids'], parent_id=parent.pk,
            tender_id=parent.tender_id, is_active=True, source_type='document_extraction').first()
            if type(accepted_id) is int else None)
        if previous is not None:
            parent = previous
        elif not metadata.get('is_new_product'):
            return {'error': 'Не удалось связать предложение с ранее принятым товаром. Повторите «Обновить».',
                    'structural': True, 'rows': [], 'removed': [], 'name': False, 'quantity': False, 'unit': False}
    from .requirement_values import fact_identity, _unit_aliases
    aliases = _unit_aliases()
    def identity(row):
        return fact_identity(row, aliases=aliases)
    try:
        before = effective_item_requirements(parent, strict=True).get("characteristics", [])
        after = effective_item_requirements(item, strict=True).get("characteristics", [])
    except ValueError as exc:
        return {"error": str(exc), "structural": True, "rows": [], "removed": [], "name": False, "quantity": False, "unit": False}
    old = {identity(row) for row in before}
    current = {identity(row) for row in after}
    covered = set(current)
    def source_identities(row):
        children = row.get("source_facts") or []
        if children:
            for child in children:
                source_identities(child)
        else:
            covered.add(identity(row))
    for row in after:
        source_identities(row)
    changes = {
        "structural": (metadata.get("relationship") != "enrich" and parent is original_parent) or bool(metadata.get("composition_changed")) or (bool(metadata.get("replaces_source_ids")) and metadata.get("relationship") != "component") or metadata.get("supply_kind") == "unclear",
        "name": normalize(item.original_text) != normalize(parent.original_text),
        "quantity": item.quantity != parent.quantity,
        "unit": normalize(item.unit).rstrip('.') != normalize(parent.unit).rstrip('.'),
        "rows": [row for row in after if identity(row) not in old],
        "removed": [row for row in before if identity(row) not in covered],
    }
    national = metadata.get("national_regime") or {}
    previous = (parent.metadata or {}).get("national_regime") or {}
    national = national if isinstance(national, dict) else {}
    previous = previous if isinstance(previous, dict) else {}
    if national.get("status") not in (None, "unknown") and national.get("basis") and national != previous:
        changes["national_regime"] = national
    return changes if any(changes.values()) or metadata.get("review_group_changed") else {}


def reviewable_document_proposals(items):
    """Return only complete replacement groups that pass the acceptance preconditions."""
    from collections import defaultdict
    groups = defaultdict(list)
    for item in items:
        if item.source_type == 'document_proposal' and not item.is_active:
            groups[item.parent_id].append(item)
    ready = []
    for parent_id, proposals in groups.items():
        if not parent_id or any((p.metadata or {}).get('analysis_incomplete') for p in proposals):
            continue
        parent = proposals[0].parent
        changes = [document_proposal_changes(p) for p in proposals]
        if not all(changes) or any(c.get('error') for c in changes):
            continue
        if len(proposals) > 1 and any(is_item_enrichment(p) for p in proposals):
            continue
        replacement_ids = (proposals[0].metadata or {}).get('replaces_source_ids', [])
        if any((p.metadata or {}).get('replaces_source_ids', []) != replacement_ids for p in proposals):
            continue
        if replacement_ids:
            from .models import TenderSourceItem
            actual = set(TenderSourceItem.objects.filter(tender_id=parent.tender_id, parent=parent, is_active=True, metadata__relationship='component').values_list('pk', flat=True))
            if parent.is_active or set(replacement_ids) != actual:
                continue
        elif not parent.is_active:
            continue
        try:
            if any((p.metadata or {}).get('relationship') == 'component' and component_total_quantity(parent.quantity, p.metadata.get('quantity_per_parent')) is None for p in proposals):
                continue
        except (ValueError, TypeError):
            continue
        ready.extend(proposals)
    return ready
