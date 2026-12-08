"""Shared document facts, owner-specific bindings and compact job references."""
from copy import deepcopy

from django.db import DEFAULT_DB_ALIAS, transaction

from tender_selection.models import DocumentPreview, TenderDocument, Tender
from .source_memory import VERSION, signature, normalize_reading_scope, validate_reading, validate_extracted_facts, apply_structural_address
from .tender_data import prepare_tender_for_write, document_preview_map


class DocumentEvidence:
    def __init__(self, job, memory, documents):
        self.job, self.memory = job, memory
        self.using = job._state.db or DEFAULT_DB_ALIAS
        prepare_tender_for_write(job.tender)
        # Capture the exact previews used by the parser, not a later current version.
        self.notification_version = signature(job.tender.notification_raw)
        previews = document_preview_map(job.tender, [doc['url'] for doc in documents.values() if not doc.get('preview_id')], using=self.using)
        self.links = {}
        for doc_id, doc in documents.items():
            preview_id = doc.get('preview_id') or (previews[doc['url']].pk if doc['url'] in previews else None)
            if preview_id is None:
                raise ValueError('Не сохранена версия документа для извлечённых сведений.')
            link, _ = TenderDocument.objects.using(self.using).get_or_create(
                tender_id=job.tender_id, source_key=doc['url'], preview_id=preview_id,
                defaults={'is_current': False})
            self.links[doc_id] = link
        self.reload()

    def reload(self):
        self.previews = DocumentPreview.objects.using(self.using).only('pk', 'structure', 'extraction').in_bulk({link.preview_id for link in self.links.values()})
        for preview in self.previews.values():
            for value in (preview.structure, preview.extraction):
                if not isinstance(value, dict) or value and value.get('version') != VERSION:
                    raise ValueError('Формат сохранённых сведений документа несовместим; исходные данные сохранены.')
        links = TenderDocument.objects.using(self.using).in_bulk({link.pk for link in self.links.values()})
        self.links = {doc_id: links[link.pk] for doc_id, link in self.links.items()}

    @staticmethod
    def fragment_key(block, occurrence):
        return signature([VERSION, occurrence['version'], block['id']])

    def restore_legacy(self, state):
        if state.get('storage') == 'documents' or state.get('version') != VERSION:
            return
        records = {}
        source_ids = {row['source_id'] for row in self.memory.inventory}
        for key, row in state.get('records', {}).items():
            block = self.memory.blocks.get(row.get('id')) if isinstance(row, dict) else None
            if block is None or state.get('fragments', {}).get(row['id']) != block:
                continue
            if self.memory.key(row['id'], self.memory.page_keys[0]) in self.memory.records:
                continue  # Shared current evidence wins over inline historical snapshots.
            row = normalize_reading_scope(row, source_ids)
            try:
                validate_reading([row], [block], source_ids)
                validate_extracted_facts([row], [block])
            except ValueError:
                continue
            records[key] = row
        self.memory.restore({**state, 'records': records,
                             'assignments': {key: row for key, row in state.get('assignments', {}).items() if key in records}})

    def restore(self):
        memory = self.memory
        source_ids = {row['source_id'] for row in memory.inventory}
        saved_refs = {ref['id']: ref for ref in (self.job.diagnostics.get('source_reading') or {}).get('records', {}).values() if 'id' in ref}
        fragments, records, assignments, policies, history = {}, {}, {}, {}, {}
        self.restored_refs = {}
        bindings = {link.pk: {} for link in self.links.values()}
        for link in self.links.values():
            for binding in link.assignments:
                if binding.get('fragment_id'):
                    previous = bindings[link.pk].get(binding['fragment_id'], {})
                    if binding.get('last_job_id', 0) >= previous.get('last_job_id', 0):
                        bindings[link.pk][binding['fragment_id']] = binding
        for identity, block in memory.blocks.items():
            key = memory.key(identity, memory.page_keys[0])
            own_ref = saved_refs.get(identity, {})
            candidates = []
            for occurrence in block['occurrences']:
                link = self.links.get(occurrence['doc_id'])
                if link is None:
                    continue
                if own_ref.get('document_id') and own_ref['document_id'] != link.pk:
                    continue
                preview = self.previews[link.preview_id]
                fragment_id = self.fragment_key(block, occurrence)
                saved_fragments = preview.structure.get('fragments') or {}
                fragment = saved_fragments.get(fragment_id, {})
                legacy = False
                if not fragment.get('read') or fragment.get('source_fragment_id') != identity:
                    # Read-only compatibility: reuse exact saved content, never a content-wide product address.
                    legacy_key = signature([VERSION, occurrence['version'], block['content_id']])
                    fragment = saved_fragments.get(legacy_key, {})
                    if not fragment.get('read') or fragment.get('source_fragment_id') != block['content_id']:
                        continue
                    legacy = True
                facts = preview.extraction.get('facts', {})
                if any(fact_key not in facts for fact_key in fragment.get('fact_keys', [])):
                    continue
                extracted = [{field: value for field, value in facts[fact_key].items() if field != 'fragment_id'}
                             for fact_key in fragment.get('fact_keys', [])]
                binding = None
                if legacy:
                    if not extracted:
                        continue  # No saved visual reading: use the normal reader.
                elif own_ref.get('binding_key'):
                    binding = next((row for row in link.assignments if row.get('binding_key') == own_ref['binding_key']), None)
                else:
                    binding = bindings[link.pk].get(fragment_id)
                binding = binding or {'scope': 'unassigned', 'source_ids': [], 'reason': 'Назначение для этого тендера ещё не проверено.'}
                original = reading_metadata(link, fragment_id, binding, self.job.pk)
                row = normalize_reading_scope(apply_structural_address({**binding, 'id': identity, 'facts': extracted}, block), source_ids)
                for field in ('fragment_id', 'binding_key', 'assignment_policy', 'last_job_id', 'reading'):
                    row.pop(field, None)
                try:
                    validate_reading([row], [block], source_ids)
                    validate_extracted_facts([row], [block])
                except ValueError:
                    continue
                policy = binding.get('assignment_policy')
                # An old address is not a verified binding after its source disappeared.
                assigned = policy and row.get('scope') == binding.get('scope') and row.get('source_ids') == binding.get('source_ids')
                ref = {'id': identity, 'document_id': link.pk, 'fragment_id': fragment_id, 'binding_key': binding['binding_key']} if not legacy and binding.get('binding_key') else None
                candidates.append((binding.get('last_job_id', 0), row, original, policy if assigned else None, ref))
            if not candidates:
                continue
            # A repeated fragment can occur in multiple documents. A current read
            # uses the newest verified binding; an old job uses its exact saved ref.
            _, row, original, policy, ref = max(candidates, key=lambda candidate: candidate[0])
            if ref:
                self.restored_refs[key] = ref
            fragments[identity], records[key] = block, row
            history[key] = {field: value for field, value in original.items()
                            if field not in {'id', 'facts', 'fragment_id', 'binding_key', 'assignment_policy', 'last_job_id', 'reading'}}
            if policy:
                assignments[key] = {field: value for field, value in row.items() if field != 'facts'}
                policies[key] = policy
        memory.restore({'version': VERSION, 'fragments': fragments, 'records': records,
                        'reading_history': history, 'assignment_policy': next(iter(policies.values()), None),
                        'assignments': assignments, 'assignment_policies': policies})

    def publish(self):
        memory, using = self.memory, self.using
        state = memory.snapshot()
        refs, assigned_refs = {}, {}
        with transaction.atomic(using=using):
            previews = {preview.pk: preview for preview in DocumentPreview.objects.using(using).select_for_update().filter(
                pk__in=sorted(self.previews)).only('pk', 'structure', 'extraction').order_by('pk')}
            links = {link.pk: link for link in TenderDocument.objects.using(using).select_for_update().filter(
                pk__in=sorted({link.pk for link in self.links.values()})).order_by('pk')}
            changed_previews, changed_links = set(), set()
            binding_keys = {link.pk: {row.get('binding_key'): row for row in link.assignments} for link in links.values()}
            for key, row in state['records'].items():
                block = memory.blocks[row['id']]
                validate_reading([row], [block], {item['source_id'] for item in memory.inventory})
                validate_extracted_facts([row], [block])
                binding = {field: deepcopy(value) for field, value in row.items() if field not in {'facts', 'id'}}
                policy = memory.assignment_policy_for(key)
                if policy:
                    binding['assignment_policy'] = policy
                for occurrence in block['occurrences']:
                    original_link = self.links[occurrence['doc_id']]
                    link, preview = links[original_link.pk], previews[original_link.preview_id]
                    if any(value and value.get('version') != VERSION for value in (preview.structure, preview.extraction)):
                        raise ValueError('Формат сохранённых сведений документа несовместим; исходные данные сохранены.')
                    fragment_id = self.fragment_key(block, occurrence)
                    source_facts = row['facts']
                    if not source_facts and row['scope'] == 'irrelevant' and block.get('text') and not block.get('image_index'):
                        # Relevance belongs to the tender; the original text remains reusable.
                        source_facts = [{'quote': block['text']}]
                    extracted = {signature([fragment_id, fact]): {**deepcopy(fact), 'fragment_id': fragment_id} for fact in source_facts}
                    fragment = {'source_fragment_id': block['id'], 'version': occurrence['version'],
                                'location': occurrence['location'], 'read': True, 'fact_keys': list(extracted)}
                    structure, extraction = preview.structure, preview.extraction
                    structure.setdefault('version', VERSION)
                    extraction.setdefault('version', VERSION)
                    existing = structure.setdefault('fragments', {}).get(fragment_id)
                    if existing and existing.get('read') and existing.get('fact_keys') and existing['fact_keys'] != fragment['fact_keys']:
                        raise ValueError('Для этой версии уже сохранено другое извлечение; повтор не заменил сведения.')
                    occurrences = list((existing or {}).get('occurrences', []))
                    address = {field: value for field, value in occurrence.items()
                               if field in {'version', 'location', 'structure', 'image_digest'}}
                    address['url'] = link.source_key
                    if address not in occurrences:
                        occurrences.append(address)
                    fragment['occurrences'] = occurrences
                    fragment['location'] = (existing or {}).get('location', fragment['location'])
                    merged = {**(existing or {}), **fragment}
                    facts = extraction.setdefault('facts', {})
                    if existing != merged or any(facts.get(key) != value for key, value in extracted.items()):
                        structure['fragments'][fragment_id] = merged
                        facts.update(extracted)
                        changed_previews.add(preview.pk)
                    entry = {**binding, 'fragment_id': fragment_id}
                    entry['binding_key'] = signature(entry)
                    saved = binding_keys[link.pk].get(entry['binding_key'])
                    if saved is None:
                        entry['last_job_id'] = self.job.pk
                        link.assignments.append(entry)
                        binding_keys[link.pk][entry['binding_key']] = entry
                        changed_links.add(link.pk)
                    elif saved.get('last_job_id', 0) < self.job.pk:
                        saved['last_job_id'] = self.job.pk
                        changed_links.add(link.pk)
                    # This is the original reading, not the latest product assignment.
                    # Keep its own classification and confirmed risk values in the
                    # existing evidence row without changing the reference key.
                    saved_entry = binding_keys[link.pk][entry['binding_key']]
                    if 'reading' not in saved_entry:
                        saved_entry['reading'] = {field: deepcopy(value) for field, value in memory.initial_reading(key).items()
                                                  if field not in {'id', 'facts', 'reading'}}
                        changed_links.add(link.pk)
                    if key not in refs:
                        refs[key] = {'id': row['id'], 'document_id': link.pk, 'fragment_id': fragment_id, 'binding_key': entry['binding_key']}
                        if memory.is_assigned(key):
                            assigned_refs[key] = refs[key]
            for pk in changed_previews:
                previews[pk].save(using=using, update_fields=['structure', 'extraction'])
            for pk in changed_links:
                link = links[pk]
                link.preview = previews[link.preview_id]
                link.full_clean()
                link.save(using=using, update_fields=['assignments', 'updated_at'])
        self.previews = previews
        self.links = {doc_id: links[link.pk] for doc_id, link in self.links.items()}
        result = {field: value for field, value in state.items() if field not in {'fragments', 'records', 'assignments', 'assignment_policies', 'reading_history'}}
        return {**result, 'storage': 'documents', 'records': refs, 'assignments': list(assigned_refs)}

    def save_conditions(self, *, complete=True):
        memory = self.memory
        if complete and not memory.binding_complete():
            raise ValueError('Чтение или привязка документов не завершены; общие условия не заменены.')
        refs = self.publish()['records']
        conditions = {purpose: [] for purpose in ('delivery', 'conditions')}
        for purpose in conditions:
            for block in memory.context({row['source_id'] for row in memory.inventory}, purpose):
                ref = refs[memory.key(block['fragment_id'], memory.page_keys[0])]
                conditions[purpose].append({key: ref[key] for key in ('document_id', 'fragment_id', 'binding_key') if key in ref})
        # Completed work on an earlier document remains historical, never current.
        with transaction.atomic(using=self.using):
            tender = Tender.objects.using(self.using).select_for_update().get(pk=self.job.tender_id)
            documents = list(TenderDocument.objects.using(self.using).select_for_update().filter(
                pk__in=[link.pk for link in self.links.values()]).order_by('pk').values('is_current', 'assignments'))
            superseded = any(row.get('last_job_id', 0) > self.job.pk for doc in documents for row in doc['assignments'])
            if complete and documents and signature(tender.notification_raw) == self.notification_version and all(doc['is_current'] for doc in documents) and not superseded:
                from .input_freshness import conditions_fingerprint
                changed = conditions_fingerprint(tender.conditions) != conditions_fingerprint(conditions)
                tender.conditions = conditions
                tender.save(using=self.using, update_fields=['conditions'])
                self.job.tender.conditions = conditions
                if changed:
                    from .tender_data import mark_tender_inputs_changed
                    mark_tender_inputs_changed(self.job.tender)
        return conditions


def condition_context(tender, job=None, *, current=True, include_risk=False, prefer_job=False):
    """Resolve references for the existing card; old archive snapshots stay readable."""
    conditions = (job.diagnostics.get('tender_conditions') if job and prefer_job and 'tender_conditions' in job.diagnostics
                  else tender.conditions if current and tender.conditions else
                  job.diagnostics.get('tender_conditions', tender.conditions) if job else tender.conditions)
    conditions = conditions or {}
    refs = [ref for rows in conditions.values() if isinstance(rows, list) for ref in rows]
    ids = {ref['document_id'] for ref in refs if isinstance(ref, dict) and 'document_id' in ref}
    if not ids:
        return conditions
    query = TenderDocument.objects.using(tender._state.db or DEFAULT_DB_ALIAS).filter(tender=tender, pk__in=ids)
    if current:
        query = query.filter(is_current=True)
    fields = ['pk', 'source_key', 'preview_id', 'preview__structure', 'preview__extraction']
    if include_risk:
        fields.append('assignments')
    links = {link.pk: link for link in query.select_related('preview').only(*fields)}
    from tender_selection.notification import parse_notification
    documents = {doc['url']: {'index': index, 'name': doc['name']} for index, doc in enumerate(
        parse_notification(tender.notification_raw or {}).get('documents', []))}
    result = {purpose: [] for purpose in conditions}
    for purpose, rows in conditions.items():
        for ref in rows:
            if 'document_id' not in ref:
                result[purpose].append(ref)
                continue
            link = links.get(ref['document_id'])
            if link is None:
                continue
            fragment = link.preview.structure.get('fragments', {}).get(ref.get('fragment_id'), {})
            facts = link.preview.extraction.get('facts', {})
            entry = {'section': fragment.get('location', ''), 'document': documents.get(link.source_key),
                'occurrences': fragment.get('occurrences', []),
                'facts': [{field: value for field, value in facts[key].items() if field != 'fragment_id'}
                          for key in fragment.get('fact_keys', []) if key in facts]}
            if include_risk:
                matching = [row for row in link.assignments if row.get('fragment_id') == ref.get('fragment_id')]
                exact = [row for row in matching if row.get('binding_key') == ref.get('binding_key')] if ref.get('binding_key') else matching
                binding = max(exact, key=lambda row: row.get('last_job_id', 0), default={})
                entry['scope'] = binding.get('scope', 'global')
                if binding.get('scope') in {'global', 'item'} and isinstance(binding.get('risk_values'), dict):
                    entry['risk_values'] = binding['risk_values']
            result[purpose].append(entry)
    return result


def reading_metadata(link, fragment_id, binding, job_id):
    """Recover first-pass classification from the same version, never an unrelated item."""
    if isinstance(binding.get('reading'), dict):
        return binding['reading']
    # Historical jobs stored the initial reading before item assignment in
    # the same list. Restrict recovery to the exact fragment and job boundary.
    original = [row for row in link.assignments if row.get('fragment_id') == fragment_id
                and not row.get('assignment_policy') and row.get('last_job_id', 0) <= job_id]
    if original:
        return max(original, key=lambda row: row.get('last_job_id', 0))
    return binding


def risk_reading_context(tender, job):
    """Read the existing job's exact source evidence, independently of item binding.
    Return confirmed excerpts and whether every read fragment has a known purpose.
    No writes, downloads or AI; old document versions are never current evidence.
    """
    state = job.diagnostics.get('source_reading') or {}
    refs = state.get('records') or {}
    if state.get('storage') != 'documents' or not refs:
        return None
    ids = {ref.get('document_id') for ref in refs.values() if isinstance(ref, dict)}
    links = {link.pk: link for link in TenderDocument.objects.using(tender._state.db or DEFAULT_DB_ALIAS)
             .filter(tender=tender, is_current=True, pk__in=ids).select_related('preview')}
    from tender_selection.notification import parse_notification
    names = {doc['url']: doc['name'] for doc in parse_notification(tender.notification_raw or {}).get('documents', [])}
    blocks, complete = [], bool(state.get('complete') and len(refs) == state.get('total'))
    for ref in refs.values():
        if not isinstance(ref, dict):
            complete = False
            continue
        link = links.get(ref.get('document_id'))
        if link is None or link.source_key not in names:
            complete = False
            continue
        fragment_id = ref.get('fragment_id')
        fragment = link.preview.structure.get('fragments', {}).get(fragment_id, {})
        binding = next((row for row in link.assignments if row.get('binding_key') == ref.get('binding_key')
                        and row.get('fragment_id') == fragment_id), None)
        if not fragment.get('read') or fragment.get('source_fragment_id') != ref.get('id') or binding is None:
            complete = False
            continue
        # Use the canonical current address of this job, not its historical classification.
        original = binding
        scope, purposes = original.get('scope'), original.get('purposes') or []
        relevant = bool(set(purposes).intersection({'conditions', 'delivery'}))
        if scope not in {'global', 'item', 'unassigned', 'irrelevant'} or (scope != 'irrelevant' and not purposes):
            complete = False
            relevant = True
        if not relevant:
            continue
        fact_map = link.preview.extraction.get('facts', {})
        keys = fragment.get('fact_keys') or []
        if not keys or any(key not in fact_map for key in keys):
            complete = False
        entry = {'section': fragment.get('location', ''), 'document': {'name': names[link.source_key]},
                 'scope': scope if scope in {'global', 'item', 'unassigned'} else 'unassigned',
                 'facts': [fact_map[key] for key in keys if key in fact_map],
                 'source_ref': {key: ref[key] for key in ('document_id', 'fragment_id') if key in ref}}
        if isinstance(original.get('risk_values'), dict):
            entry['risk_values'] = original['risk_values']
        if original.get('risk_unresolved_fields'):
            entry['risk_review_pending'] = True
        blocks.append(entry)
    return {'conditions': blocks}, complete
