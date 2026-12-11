"""Operator-only read-only inspection; no HTTP views, document fetches or model calls."""
import json
import os
from collections import Counter
from pathlib import Path


DOCUMENT_PURPOSE_SIGNALS = {
    'technical': ('характерист', 'техническ', 'спецификац', 'комплектност', 'материал',
                  'размер', 'маркиров', 'состав издел', 'технолог', 'описание объект'),
    'general': ('поставк', 'приемк', 'приёмк', 'оплат', 'гарант', 'контракт', 'срок',
                'упаковк', 'национальн режим'),
}


def incomplete_response_summary(diagnostics):
    """Inspect saved output structure without publishing customer text in CI logs."""
    import re
    entries = diagnostics.get('enrichment') or []
    entries = [entries] if isinstance(entries, dict) else entries
    result = []
    for entry in entries:
        evidence = entry.get('incomplete_response') or {}
        if not evidence:
            continue
        text = evidence.get('content') or ''
        summary = {key: value for key, value in evidence.items() if key != 'content'}
        summary['captured_characters'] = len(text)
        summary['json_key_counts'] = {key: len(re.findall(r'"' + key + r'"\s*:', text)) for key in ('items', 'parent_source_item_id', 'characteristics', 'name', 'value', 'keep_refs', 'baseline_refs', 'document_facts', 'reason', 'evidence')}
        # Complete response rows can be decoded even when the final row is cut off.
        start = re.search(r'"items"\s*:\s*\[', text)
        rows, offset = [], start.end() if start else len(text)
        decoder = json.JSONDecoder()
        while offset < len(text):
            offset += len(text[offset:]) - len(text[offset:].lstrip(' \r\n\t,'))
            try:
                row, offset = decoder.raw_decode(text, offset)
            except ValueError:
                break
            if not isinstance(row, dict):
                break
            facts = (row.get('requirements') or {}).get('characteristics') or []
            rows.append({'characters': len(json.dumps(row, ensure_ascii=False)),
                'field_characters': {key: len(json.dumps(value, ensure_ascii=False)) for key, value in row.items()},
                'fact_count': len(facts),
                'unique_facts': len({json.dumps(fact, ensure_ascii=False, sort_keys=True) for fact in facts})})
        summary['complete_rows'] = rows
        result.append(summary)
    return result


def inspect_card_routes(tender):
    """Render the real read-only card and exercise its route endpoints; emit counts only."""
    from django.contrib.auth import get_user_model
    from django.test import RequestFactory
    from django.urls import reverse, resolve
    from lxml import html
    from unittest.mock import patch
    user = get_user_model().objects.filter(is_superuser=True, is_active=True).order_by('pk').first()
    if not user:
        return {'administrator_available': False}
    factory = RequestFactory()
    def request(path, data=None):
        value = factory.get(path, data=data or {}, secure=True, HTTP_HOST='test.admin.psodin.ru')
        value.user, value.session = user, {}
        return value
    def read(path, data=None):
        match = resolve(path)
        return match.func(request(path, data), *match.args, **match.kwargs)
    with patch('tender_selection.views.notification_for', side_effect=AssertionError('Read-only snapshot fetched notification')), patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Read-only card called model')):
        response = read(reverse('tender_selection:detail', args=[tender.pk]), {'analysis_snapshot': '1', 'full_card': '1'})
        tree = html.fromstring(response.content)
        # Routes are embedded in the working product card, not fetched by
        # the retired data-source-route link.
        products = tree.xpath('//*[@data-product-key and starts-with(@data-product-key, "source-")][.//*[@data-product-route-context]]')
        ids = [int(node.get('data-product-key').removeprefix('source-')) for node in products]
        statuses = [read(reverse('tender_selection:item_route', args=[tender.pk, source_id])).status_code for source_id in ids]
    from tenders.models import TenderComputeJob
    from tenders.calculation_v2_pipeline import source_route_snapshots
    job = TenderComputeJob.objects.filter(tender=tender, version__startswith='v2').order_by('-pk').first()
    diagnostics = (job.diagnostics or {}) if job else {}
    routes = source_route_snapshots(tender)
    return {'card_http_status': response.status_code, 'route_link_count': len(ids),
        'unique_route_links': len(set(ids)), 'route_endpoint_statuses': statuses,
        'latest_job': {'id': job.pk, 'status': job.status,
            'error': job.error,
            'stages': {name: {key: value.get(key) for key in ('state', 'outcome', 'warning')}
                       for name, value in (diagnostics.get('stages') or {}).items()},
            'gaps': diagnostics.get('analysis_gaps'),
            'reading': {key: (diagnostics.get('source_reading') or {}).get(key) for key in ('read', 'total', 'complete')},
        } if job else None,
        'saved_routes': [{'source_id': source_id, 'name': route['name'], 'state': route['state'],
                          'plan_id': route['plan_id'], 'steps': len(route['steps']),
                          'reason': route['reason'], 'missing_inputs': route['missing_inputs']}
                         for source_id, route in routes.items()]}



def document_input_profile(tender):
    """Measure the existing prompt from cached data; never fetch or call a model."""
    from unittest.mock import patch
    from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality
    from tenders.tender_data import active_calculation_items
    def size(value):
        return len(json.dumps(value, ensure_ascii=False, default=str))
    report = {}
    def capture(prompt, **kwargs):
        offset = prompt.index('{"notification_items":')
        payload = json.loads(prompt[offset:])
        report.update(prompt_characters=len(prompt), prompt_utf8_bytes=len(prompt.encode('utf-8')),
            instruction_characters=offset, section_characters={key: size(value) for key, value in payload.items()})
        report['documents'] = []
        for doc in payload['documents']:
            cells = [cell for table in doc.get('tables', []) for row in table['rows'] for cell in row if cell]
            report['documents'].append({'text_characters': len(doc['text']), 'table_json_characters': size(doc.get('tables', [])),
                'table_cell_characters': sum(map(len, cells)), 'cell_characters_found_in_text': sum(len(cell) for cell in cells if cell in doc['text'])})
        raw = payload.get('notification_payload') or {}
        source = raw.get('source') or raw
        report['notification_sections'] = {key: size(value) for key, value in source.items()}
        return {'items': []}, {}
    sources = active_calculation_items(tender)
    with patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=capture):
        GatewayDocumentEnricher().extract_tender(tender=tender, source_items=sources, documents=assess_quality(tender, sources)['documents'])
    return report


def source_reading_history(tender):
    from collections import Counter
    from tenders.models import TenderComputeJob
    from tenders.source_memory import validate_extracted_facts, validate_reading
    history = []
    jobs = TenderComputeJob.objects.filter(tender=tender, diagnostics__source_reading__isnull=False).order_by('-pk')[:3]
    for job in jobs:
        memory = job.diagnostics.get('source_reading') or {}
        blocks = memory.get('fragments') or {}
        source_ids = set(tender.v2_source_items.values_list('pk', flat=True))
        errors, samples = Counter(), []
        for name, stage in job.diagnostics.get('stages', {}).items():
            if not name.startswith('reading:'):
                continue
            for row in stage.get('result') or []:
                block = blocks.get(row.get('id'))
                if block is None:
                    errors['Unknown fragment'] += 1
                    continue
                try:
                    validate_reading([row], [block], source_ids)
                    validate_extracted_facts([row], [block])
                except ValueError as exc:
                    errors[str(exc)] += 1
                    if len(samples) < 2:
                        samples.append({'error': str(exc), 'id': row.get('id'), 'source_excerpt': block.get('text', '')[:300], 'location': block.get('location')})
        read_ids = {row.get('id') for row in memory.get('records', {}).values()}
        scopes = Counter(row.get('scope') for row in memory.get('records', {}).values())
        assignments = memory.get('assignments') or {}
        binding_scopes = Counter(row.get('scope') for row in assignments.values())
        inventory = {}
        for source in tender.v2_source_items.filter(is_active=True):
            key = (source.original_text, str(source.quantity), source.unit)
            inventory.setdefault(key, []).append({'id': source.pk, 'index': source.metadata.get('notification_index'),
                'source_type': source.source_type, 'parent_id': source.parent_id, 'source_key': source.source_key})
        history.append({'job_id': job.pk, 'gaps': job.diagnostics.get('analysis_gaps'),
            'binding': {'stage': job.diagnostics.get('stages', {}).get('source_binding'),
                'assigned': len(assignments), 'scopes': dict(binding_scopes),
                'duplicate_positions': [rows for rows in inventory.values() if len(rows) > 1],
                'unresolved_locations': [{key: blocks.get(row.get('id'), {}).get(key) for key in ('location', 'structure')}
                    for row in assignments.values() if row.get('scope') == 'unassigned'][:5],
                'purposes': dict(Counter(purpose for row in assignments.values() for purpose in row.get('purposes', []))),
                'unresolved_reasons': list(dict.fromkeys(row.get('reason', '') for row in assignments.values() if row.get('scope') == 'unassigned'))[:10]},
            'scopes': dict(scopes), 'remaining_count': len(blocks) - len(read_ids),
            'largest_remaining': sorted([{'id': key, 'location': block.get('location'), 'bytes': len(block.get('text', '').encode())} for key, block in blocks.items() if key not in read_ids], key=lambda row: row['bytes'], reverse=True)[:3],
            'coverage': {key: memory.get(key) for key in ('total', 'read', 'complete')},
            'validation_errors': dict(errors), 'samples': samples})
    return history


def saved_document_metadata(tender):
    """Return bounded metadata for cached tender documents without document text."""
    from lxml import html
    from tender_selection.models import DocumentPreview, TenderDocument
    from tender_selection.notification import parse_notification
    from tenders.models import TenderComputeJob

    documents = parse_notification(tender.notification_raw or {}).get('documents', [])
    latest = TenderComputeJob.objects.filter(tender=tender, version__startswith='v2').order_by('-pk').first()
    reading = (latest.diagnostics or {}).get('source_reading') if latest else {}
    fragments = (reading or {}).get('fragments') or {}
    address_types = Counter()
    for block in fragments.values():
        location = str(block.get('location') or '')
        structure = block.get('structure') or {}
        address_types['table'] += bool(structure.get('table') or 'Таблица ' in location)
        address_types['page'] += bool(structure.get('page') or 'Страница ' in location)
        address_types['section'] += bool(structure.get('headings') or ' / ' in location)
    rows = []
    for document in documents:
        url = document.get('url') or ''
        link = TenderDocument.objects.filter(tender=tender, source_key=url, is_current=True).select_related('preview').order_by('-pk').first()
        preview = link.preview if link else DocumentPreview.objects.filter(url=url).order_by('-pk').first()
        name = document.get('name') or (preview.filename if preview else '')
        row = {'name': name, 'format': Path(name).suffix.lower().lstrip('.') or (preview.kind if preview else ''),
               'cached': preview is not None}
        if name.lower().endswith('.odt'):
            row['source_url'] = url
        if preview:
            try:
                root = html.fragment_fromstring(preview.html or '<div/>', create_parent='div')
                warnings = [node.get('data-document-warning') or 'notice' for node in root.xpath('.//*[@data-document-warning]')]
            except (ValueError, TypeError):
                warnings = ['invalid-html']
            error = (preview.error or '').casefold()
            if not error:
                error_type = ''
            elif 'формат не поддерживается' in error or 'unsupported' in error:
                error_type = 'unsupported-format'
            elif any(value in error for value in ('недоступ', 'http', 'ссылка', 'скач', 'timeout', 'время ожидания')):
                error_type = 'external-unavailable'
            elif 'преобраз' in error:
                error_type = 'conversion'
            else:
                error_type = 'extraction'
            row.update(kind=preview.kind, parser_version=preview.parser_version,
                       warning_types=sorted(set(warnings)), truncated='truncated' in warnings,
                       has_error=bool(error), error_type=error_type,
                       saved_fragment_count=len((preview.structure or {}).get('fragments') or {}))
            for block in (preview.structure or {}).get('fragments', {}).values():
                location = str(block.get('location') or '')
                structure = block.get('structure') or {}
                address_types['table'] += bool(structure.get('table') or 'Таблица ' in location)
                address_types['page'] += bool(structure.get('page') or 'Страница ' in location)
                address_types['section'] += bool(structure.get('headings') or ' / ' in location)
        rows.append(row)
    return {'documents': rows, 'document_count': len(rows), 'reading_fragment_count': len(fragments),
            'address_types': dict(address_types)}


def replay_saved_binding(tender):
    """Replay saved binding rows through current validators; never save or call a provider."""
    from unittest.mock import patch
    from tenders.models import TenderComputeJob
    from django.db import DEFAULT_DB_ALIAS
    from tender_selection.models import TenderDocument
    from tenders.calculation_v2_pipeline import (GatewayDocumentEnricher, _fingerprint, assess_quality,
        document_analysis_sources)
    from tenders.document_evidence import DocumentEvidence
    from tenders.source_memory import SourceMemory, document_blocks, resolve_assignment_rows
    job = TenderComputeJob.objects.filter(tender=tender, diagnostics__source_reading__isnull=False).order_by('-pk').first()
    if not job:
        return {'available': False}
    diagnostics = job.diagnostics or {}
    state = diagnostics.get('source_reading') or {}
    engine = GatewayDocumentEnricher(max_cost_rub='0')
    sources = list(document_analysis_sources(tender)[0].values())
    with patch('tender_selection.services.documents_html'):
        engine.prepare_stages(tender, sources, assess_quality(tender, sources)['documents'])
    inventory = [{'source_id': pk, 'label': row['name']} for pk, row in engine.working_context.items()]
    source_versions = {pk: _fingerprint(engine.normalized_notification_items.get(pk)) for pk in engine.stage_sources}
    memory = SourceMemory(document_blocks(engine.document_lookup, engine.document_images), inventory,
                          _fingerprint([engine.model, engine.thinking, engine.reasoning_effort]), source_versions)
    memory.source_map = {doc_id: {'url': doc['url'], 'name': doc['name']}
                         for doc_id, doc in engine.document_lookup.items()}
    using = job._state.db or DEFAULT_DB_ALIAS
    links = {}
    for doc_id, document in engine.document_lookup.items():
        query = TenderDocument.objects.using(using).filter(tender_id=job.tender_id,
                                                            source_key=document['url'])
        if document.get('preview_id'):
            query = query.filter(preview_id=document['preview_id'])
        link = query.order_by('-is_current', '-pk').first()
        if link is None:
            raise ValueError('Saved document version is not linked to the replayed job')
        links[doc_id] = link
    evidence = DocumentEvidence.__new__(DocumentEvidence)
    evidence.job, evidence.memory, evidence.using, evidence.links = job, memory, using, links
    evidence.reload()
    evidence.restore()
    image_blocks = []
    for block in memory.blocks.values():
        if not block.get('image_index'):
            continue
        key = memory.key(block['id'], memory.page_keys[0])
        row = memory.records.get(key) or {}
        image_blocks.append({
            'doc_id': block.get('doc_id'), 'location': block.get('location'),
            'occurrences': [entry.get('location') for entry in block.get('occurrences', [])],
            'read': bool(row), 'scope': row.get('scope'),
            'fact_count': len(row.get('facts') or []), 'purposes': row.get('purposes'),
            'reason': row.get('reason'),
            'assigned': key in memory.assignments,
        })
    import base64
    import io
    from PIL import Image
    image_metrics = {}
    for index, data_url in enumerate(engine.document_images, 1):
        raw = base64.b64decode(data_url.split(',', 1)[1])
        with Image.open(io.BytesIO(raw)) as image:
            image_metrics[index] = {'width': image.width, 'height': image.height,
                                    'format': image.format, 'bytes': len(raw)}
    image_documents = [
        {'doc_id': doc_id, 'name': document.get('name'),
         'images': [{'index': index, **image_metrics[index]}
                    for index in document.get('image_indexes', [])]}
        for doc_id, document in engine.document_lookup.items()
        if document.get('image_indexes')
    ]
    import re
    from lxml import html as html_parser
    labels = {row['source_id']: row['label'] for row in inventory}
    image_contexts = []
    for doc_id, document in engine.document_lookup.items():
        link = evidence.links.get(doc_id)
        preview = evidence.previews.get(link.preview_id) if link else None
        root = html_parser.fragment_fromstring((preview.html if preview else '') or '<div/>', create_parent='div')
        embedded = [node for node in root.xpath('.//img') if str(node.get('src') or '').startswith('data:image/')]
        for index, node in zip(document.get('image_indexes', []), embedded):
            containers = node.xpath('ancestor::tr[1] | ancestor::p[1]')
            nearby = containers[0] if containers else node.getparent()
            text = ' '.join(' '.join(nearby.itertext()).split()) if nearby is not None else ''
            tokens = set(re.findall(r'[0-9A-Za-zА-Яа-яЁё]+', text.casefold()))
            matched = [source_id for source_id, label in labels.items()
                       if set(re.findall(r'[0-9A-Za-zА-Яа-яЁё]+', label.casefold())) & tokens]
            image_contexts.append({'doc_id': doc_id, 'image_index': index,
                                   'container': nearby.tag if nearby is not None else '',
                                   'context_characters': len(text), 'matched_source_ids': matched})
    memory.clear_assignment_marks()
    stages, singular, empty_unassigned, errors = [], 0, 0, []
    for name, stage in (diagnostics.get('stages') or {}).items():
        if not name.startswith('binding:') or not isinstance(stage.get('result'), list):
            continue
        fragment_ids = stage.get('fragment_ids') or []
        blocks = [memory.blocks[identity] for identity in fragment_ids if identity in memory.blocks]
        aliases = {alias: block['id'] for index, block in enumerate(blocks)
                   for alias in (f'b{index}', str(index))}
        rows = resolve_assignment_rows(stage['result'], aliases)
        singular += sum('source_id' in row for row in rows if isinstance(row, dict))
        empty_unassigned += sum(row.get('scope') == 'unassigned' and row.get('purposes') == []
                                for row in rows if isinstance(row, dict))
        before = len(memory.assignments)
        error = ''
        try:
            memory.assign(rows, blocks)
        except ValueError as exc:
            error = str(exc)
            errors.append({'stage': name, 'error': error[:300]})
        stages.append({'stage': name, 'rows': len(rows), 'requested_blocks': len(fragment_ids),
                       'matched_blocks': len(blocks), 'stale_block_addresses': len(fragment_ids) - len(blocks),
                       'accepted': len(memory.assignments) - before, 'error': error[:300]})
    assignments = list(memory.assignments.values())
    source_ids = {pk for row in assignments if row.get('scope') == 'item' for pk in row.get('source_ids', [])}
    return {'available': True, 'job_id': job.pk, 'reading': {key: state.get(key) for key in ('read', 'total', 'complete')},
            'stages': stages, 'accepted': len(assignments), 'pending': len(memory.pending_assignments()),
            'singular_source_id_rows': singular, 'empty_purpose_unassigned_rows': empty_unassigned,
            'assigned_source_ids': sorted(source_ids), 'errors': errors,
            'image_documents': image_documents, 'image_blocks': image_blocks,
            'image_contexts': image_contexts,
            'accepted_ids_match_requested_blocks': all(row.get('id') in memory.blocks for row in assignments),
            'routes_not_created': True, 'model_called': False}


def document_scout_experiment(tender):
    """Measure a conservative structural preselection against saved evidence."""
    import re
    import time
    import tracemalloc
    from unittest.mock import patch
    from django.db import DEFAULT_DB_ALIAS
    from tender_selection.models import TenderDocument
    from tenders.calculation_v2_pipeline import (GatewayDocumentEnricher, _fingerprint, assess_quality,
        document_analysis_sources)
    from tenders.document_evidence import DocumentEvidence
    from tenders.models import TenderComputeJob
    from tenders.source_memory import SourceMemory, document_blocks

    job = TenderComputeJob.objects.filter(tender=tender, diagnostics__source_reading__isnull=False).order_by('-pk').first()
    if not job:
        return {'available': False, 'reason': 'saved_reading_missing'}
    engine = GatewayDocumentEnricher(max_cost_rub='0')
    sources = list(document_analysis_sources(tender)[0].values())
    with patch('tender_selection.services.documents_html'):
        considered = engine.prepare_stages(tender, sources, assess_quality(tender, sources)['documents'])['documents']
    inventory = [{'source_id': pk, 'label': row['name']} for pk, row in engine.working_context.items()]
    source_versions = {pk: _fingerprint(engine.normalized_notification_items.get(pk)) for pk in engine.stage_sources}
    memory = SourceMemory(document_blocks(engine.document_lookup, engine.document_images), inventory,
                          _fingerprint([engine.model, engine.thinking, engine.reasoning_effort]), source_versions)
    using = job._state.db or DEFAULT_DB_ALIAS
    links = {}
    for doc_id, document in engine.document_lookup.items():
        query = TenderDocument.objects.using(using).filter(tender_id=job.tender_id, source_key=document['url'])
        if document.get('preview_id'):
            query = query.filter(preview_id=document['preview_id'])
        link = query.order_by('-is_current', '-pk').first()
        if link is not None:
            links[doc_id] = link
    evidence = DocumentEvidence.__new__(DocumentEvidence)
    evidence.job, evidence.memory, evidence.using, evidence.links = job, memory, using, links
    evidence.reload()
    evidence.restore()

    def normalized_tokens(value):
        return {token for token in re.findall(r'[0-9A-Za-zА-Яа-яЁё]+', str(value).casefold())
                if len(token) >= 4 or token.isdigit()}
    label_tokens = [normalized_tokens(row['label']) for row in inventory]
    token_frequency = Counter(token for tokens in label_tokens for token in tokens)
    distinctive = {token for token, count in token_frequency.items() if count <= max(1, len(label_tokens) // 2)}
    blocks = list(memory.blocks.values())
    full_payload = [{key: block[key] for key in ('id', 'doc_id', 'location', 'text', 'structure', 'table_context', 'image_index')
                     if key in block} for block in blocks]
    tracemalloc.start()
    started = time.perf_counter()
    direct = {block['id'] for block in blocks
              if block.get('image_index') or (normalized_tokens(block.get('text')) & distinctive)}
    matched_sections = {(occurrence.get('doc_id'), tuple((occurrence.get('structure') or {}).get('headings') or []))
                        for identity in direct for occurrence in memory.blocks[identity]['occurrences']
                        if (occurrence.get('structure') or {}).get('headings')}
    selected = set(direct)
    for block in blocks:
        if block.get('table_context'):
            selected.add(block['id'])
            continue
        if any((occurrence.get('doc_id'), tuple((occurrence.get('structure') or {}).get('headings') or []))
               in matched_sections for occurrence in block['occurrences']):
            selected.add(block['id'])
    outline = []
    seen_outline = set()
    for block in blocks:
        for occurrence in block['occurrences']:
            structure = occurrence.get('structure') or {}
            entry = (occurrence.get('doc_id'), tuple(structure.get('headings') or []), structure.get('table'))
            if entry not in seen_outline:
                seen_outline.add(entry)
                outline.append({'doc_id': entry[0], 'headings': list(entry[1]), 'table': entry[2]})
    selected_payload = [row for row in full_payload if row['id'] in selected]
    serialized = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str).encode())
    selected_bytes = serialized({'outline': outline, 'blocks': selected_payload})
    full_bytes = serialized({'blocks': full_payload})
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    page_key = memory.page_keys[0]
    known = {identity for identity in memory.blocks
             if (memory.records.get(memory.key(identity, page_key)) or {}).get('scope') != 'irrelevant'
             and memory.key(identity, page_key) in memory.records}
    missed = known - selected
    tracemalloc.start()
    purpose_started = time.perf_counter()
    def purpose_signals(block):
        labels = []
        document = engine.document_lookup.get(block['doc_id']) or {}
        labels.append(document.get('name') or '')
        labels.extend((block.get('structure') or {}).get('headings') or [])
        context = block.get('table_context') or {}
        for row in context.get('table_start') or []:
            labels.extend(cell if isinstance(cell, str) else str(cell.get('text') or '') for cell in row)
        value = ' '.join(labels).casefold()
        return {purpose: [signal for signal in signals if signal in value]
                for purpose, signals in DOCUMENT_PURPOSE_SIGNALS.items()}
    purpose = {}
    purpose_reasons = {}
    for block in blocks:
        signals = purpose_signals(block)
        item_match = bool(normalized_tokens(block.get('text')) & distinctive)
        technical = bool(signals['technical']) or (item_match and bool(block.get('table_context')))
        general = bool(signals['general'])
        if technical and not general:
            bucket = 'technical'
        elif general and not technical and not item_match:
            bucket = 'general'
        else:
            bucket = 'unknown_both'
        purpose[block['id']] = bucket
        purpose_reasons[block['id']] = {'technical_signals': signals['technical'],
                                        'general_signals': signals['general'],
                                        'item_match': item_match,
                                        'table': bool(block.get('table_context'))}
    technical_plan = {identity for identity, bucket in purpose.items() if bucket != 'general'}
    general_plan = {identity for identity, bucket in purpose.items() if bucket != 'technical'}
    technical_payload = [row for row in full_payload if row['id'] in technical_plan]
    general_payload = [row for row in full_payload if row['id'] in general_plan]
    outline_bytes = serialized({'outline': outline})
    technical_bytes = serialized({'outline': outline, 'blocks': technical_payload})
    general_bytes = serialized({'outline': outline, 'blocks': general_payload})
    known_item = {identity for identity in known
                  if memory.records[memory.key(identity, page_key)].get('scope') == 'item'}
    known_general = known - known_item
    lost_item = known_item - technical_plan
    lost_general = known_general - general_plan
    first_missed_purposes = Counter()
    for identity in missed:
        for value in memory.records[memory.key(identity, page_key)].get('purposes') or []:
            first_missed_purposes[value] += 1
    missed_item_examples = []
    for identity in sorted(known_item - selected)[:5]:
        block = memory.blocks[identity]
        missed_item_examples.append({'id': identity, 'doc_id': block['doc_id'],
                                     'location': block['location'],
                                     'new_bucket': purpose[identity],
                                     'reason': purpose_reasons[identity],
                                     'address_preserved': identity in memory.blocks})
    purpose_elapsed_ms = round((time.perf_counter() - purpose_started) * 1000, 3)
    _, purpose_peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {'available': True, 'job_id': job.pk, 'items': len(inventory), 'documents': len(engine.document_lookup),
            'cache_states': dict(Counter(row['reading_status'] for row in considered)),
            'full_fragments': len(blocks), 'selected_fragments': len(selected),
            'ambiguous_fragments_available_for_lookup': len(blocks) - len(selected),
            'full_serialized_bytes': full_bytes, 'selected_serialized_bytes': selected_bytes,
            'reduction_percent': round((1 - selected_bytes / full_bytes) * 100, 2) if full_bytes else 0,
            'known_relevant_fragments': len(known), 'retained_known_relevant': len(known & selected),
            'missed_known_relevant': len(missed),
            'coverage_percent': round(len(known & selected) * 100 / len(known), 2) if known else None,
            'missed_scopes': dict(Counter(memory.records[memory.key(identity, page_key)]['scope'] for identity in missed)),
            'first_missed_saved_purposes': dict(first_missed_purposes),
            'elapsed_ms': elapsed_ms, 'peak_memory_bytes': peak_bytes,
            'context_unit': 'serialized UTF-8 bytes, not tokens', 'model_called': False,
            'persisted_writes': False, 'integrated': False,
            'purpose_experiment': {
                'map_bytes': outline_bytes,
                'buckets': dict(Counter(purpose.values())),
                'technical_plan_fragments': len(technical_plan),
                'technical_plan_bytes': technical_bytes,
                'technical_reduction_percent': round((1 - technical_bytes / full_bytes) * 100, 2) if full_bytes else 0,
                'general_plan_fragments': len(general_plan),
                'general_plan_bytes': general_bytes,
                'combined_plan_bytes': technical_bytes + general_bytes,
                'combined_change_percent': round((1 - (technical_bytes + general_bytes) / full_bytes) * 100, 2) if full_bytes else 0,
                'known_item_fragments': len(known_item),
                'known_general_fragments': len(known_general),
                'lost_item_from_technical_plan': len(lost_item),
                'lost_general_from_general_plan': len(lost_general),
                'excluded_from_all_plans': len(set(memory.blocks) - technical_plan - general_plan),
                'unknown_fragments': sum(bucket == 'unknown_both' for bucket in purpose.values()),
                'elapsed_ms': purpose_elapsed_ms,
                'peak_memory_bytes': purpose_peak_bytes,
                'addresses_preserved': all(row['id'] in memory.blocks for row in technical_payload + general_payload),
                'table_context_preserved': all(row.get('table_context') == memory.blocks[row['id']].get('table_context')
                                               for row in technical_payload + general_payload),
                'first_missed_item_examples': missed_item_examples,
                'prediction_only': True,
            }}


def scout_sample_candidates(exclude_number):
    """Return varied saved readings for additional operator-selected experiments."""
    from tenders.models import TenderComputeJob
    candidates = []
    seen = set()
    for job in TenderComputeJob.objects.filter(diagnostics__source_reading__complete=True).select_related('tender').order_by('-pk')[:100]:
        number = job.tender.purchase_number
        state = (job.diagnostics or {}).get('source_reading') or {}
        key = (number, state.get('total'))
        if number == exclude_number or number in seen or not state.get('total'):
            continue
        seen.add(number)
        candidates.append({'number': number, 'fragments': state.get('total'),
                           'items': job.tender.v2_source_items.filter(parent__isnull=True).count()})
    return sorted(candidates, key=lambda row: (row['items'], row['fragments']))[:8]


def inspect_original_document(tender, requested_name):
    """Fetch one explicitly selected EIS attachment and exercise existing bounded readers."""
    if not requested_name:
        return None
    from hashlib import sha256
    from lxml import html as html_parser
    from tender_selection.notification import parse_notification
    from tender_selection.services import _fetch_doc_bytes
    from tender_selection import documents, office
    from tenders.document_enrichment import document_table_payload
    from tenders.source_memory import document_blocks

    matches = [doc for doc in parse_notification(tender.notification_raw or {}).get('documents', [])
               if doc.get('name') == requested_name]
    if len(matches) != 1:
        raise ValueError('Expected exactly one saved attachment with the requested name')
    document = matches[0]
    data = _fetch_doc_bytes(tender, document['url'], requested_name)
    extension = Path(requested_name).suffix.lower().lstrip('.')
    if extension != 'odt':
        raise ValueError('Original inspection is limited to the confirmed ODT case')
    office.OFFICE_EXTENSIONS.add('odt')
    converted = office.convert_office(data, requested_name, 'docx')
    preview = documents._docx_html(converted)
    root = html_parser.fragment_fromstring(preview, create_parent='div')
    tables = document_table_payload(preview)
    blocks = document_blocks({1: {'url': document['url'], 'source_html': preview,
                                   'evidence_text': ' '.join(root.itertext()),
                                   'tables': tables, 'image_indexes': []}})
    return {'name': requested_name, 'source_sha256': sha256(data).hexdigest(), 'source_bytes': len(data),
            'converted_bytes': len(converted), 'paragraphs': len(root.xpath('.//p')),
            'tables': len(root.xpath('.//table')), 'fragments': len(blocks),
            'warnings': len(root.xpath('.//*[@data-document-warning]')), 'model_called': False,
            'persisted_writes': False}


def collect_report(number):
    from tender_selection.models import Tender
    from tender_selection.notification import parse_notification
    from tenders.tender_data import active_calculation_items
    from tenders.document_enrichment import effective_item_requirements, notification_origin, notification_quote_source
    from tenders.models import TenderComputeJob

    tender = Tender.objects.get(purchase_number=number)
    import re
    national_fields = []
    def inspect_fields(value, path="$", relevant=False):
        if len(national_fields) >= 80:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                hit = relevant or bool(re.search(r"national|origin|admission|restrict|prefer|prohib|foreign|advantage|нацреж|происхожд|огранич|запрет", key, re.I))
                inspect_fields(child, path + "." + key, hit)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                inspect_fields(child, path + f"[{index}]", relevant)
        elif relevant:
            national_fields.append({"path": path, "value": str(value)[:500]})
    inspect_fields(tender.notification_raw or {})
    notification = parse_notification(tender.notification_raw or {}).get('items', [])
    items = []
    for item in active_calculation_items(tender):
        origin = notification_origin(item)
        position = (origin.metadata or {}).get('notification_index') if origin else None
        original = notification[position] if isinstance(position, int) and 0 <= position < len(notification) else {}
        facts = effective_item_requirements(item).get('characteristics', [])
        items.append({
            'name': item.original_text, 'type': item.source_type, 'relationship': item.metadata.get('relationship'),
            'quantity': item.quantity, 'unit': item.unit, 'notification_position': position + 1 if position is not None else None,
            'parent_name': item.parent.original_text if item.parent_id else None,
            'parent_type': item.parent.source_type if item.parent_id else None,
            'stored_fact_count': len((item.requirements or {}).get('characteristics', [])),
            'effective_fact_count': len(facts), 'effective_facts': facts,
            'same_item_quote_eligible': notification_quote_source(item) is not None,
            'original_name': original.get('name'), 'original_quantity': original.get('quantity'),
            'original_unit_price': original.get('price'), 'original_total': original.get('sum'),
        })
    from tenders.document_enrichment import document_proposal_changes
    pending = list(tender.v2_source_items.filter(source_type="document_proposal", is_active=False).select_related("parent"))
    pending_changes = [{"name": item.original_text, "changes": bool(document_proposal_changes(item))} for item in pending]
    latest = TenderComputeJob.objects.filter(tender=tender, version__startswith='v2').order_by('-pk').values('version', 'status', 'completed_at', 'error', 'diagnostics').first()
    if latest:
        from types import SimpleNamespace
        from tenders.analysis_presentation import analysis_issues
        latest['issues'] = analysis_issues(SimpleNamespace(**latest))
        diagnostics = latest.pop('diagnostics') or {}
        latest['incomplete_response_summary'] = incomplete_response_summary(diagnostics)
        latest['enrichment_metrics'] = [{key: entry.get(key) for key in ('outcome', 'model', 'reasoning_effort', 'thinking', 'duration_ms', 'cost_rub')} | {
            'usage': entry.get('usage') or entry.get('extraction', {}).get('usage'),
            'accepted_count': entry.get('extraction', {}).get('accepted_count'),
        } for entry in diagnostics.get('enrichment', []) if isinstance(entry, dict)]
        latest['rejections'] = [entry.get('extraction', {}).get('rejections', []) for entry in diagnostics.get('enrichment', []) if isinstance(entry, dict)]
        latest['enrichment_state'] = diagnostics.get('enrichment_state')
        latest['reading_response_shapes'] = []
        for stage_name, stage in (diagnostics.get('stages') or {}).items():
            if not stage_name.startswith('reading:') or not isinstance(stage, dict):
                continue
            for row in stage.get('result') or []:
                if not isinstance(row, dict):
                    latest['reading_response_shapes'].append({'stage': stage_name, 'row_type': type(row).__name__})
                    continue
                facts = row.get('facts')
                latest['reading_response_shapes'].append({
                    'stage': stage_name,
                    'state': stage.get('state'),
                    'validation_error': stage.get('validation_error'),
                    'row_keys': sorted(row),
                    'fact_keys': [sorted(fact) if isinstance(fact, dict) else [type(fact).__name__]
                                  for fact in facts] if isinstance(facts, list) else None,
                    'fact_count': len(facts) if isinstance(facts, list) else None,
                })
        if diagnostics.get('stages'):
            from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, document_analysis_sources, assess_quality
            from unittest.mock import patch
            engine = GatewayDocumentEnricher(max_cost_rub='10')
            sources = list(document_analysis_sources(tender)[0].values())
            with patch('tender_selection.services.documents_html'):
                prepared = engine.prepare_stages(tender, sources, assess_quality(tender, sources)['documents'])
            latest['staged_context'] = {'characters': len(engine.shared_context), 'utf8_bytes': len(engine.shared_context.encode('utf-8')), 'sections': {key: len(json.dumps(value, ensure_ascii=False)) for key, value in json.loads(engine.shared_context).items()}, 'documents': [{key: doc.get(key) for key in ('name', 'image_indexes')} | {'paragraph_chars': len(doc['text']), 'table_chars': len(json.dumps(doc['tables'], ensure_ascii=False)), 'evidence_chars': len(doc['evidence_text'])} for doc in engine.stage_documents]}
            normalize = lambda value: ' '.join(str(value).split()).casefold()
            latest['structure_evidence_check'] = [{'kind': row.get('kind'), 'doc_id': row.get('doc_id'), 'goods': row.get('goods'), 'reason': row.get('reason'), 'quote': row.get('quote'), 'exact_match': normalize(row.get('quote')) in normalize(engine.document_lookup.get(row.get('doc_id'), {}).get('evidence_text', ''))} for row in diagnostics['stages'].get('structure', {}).get('result', [])]
            latest['tz_evidence_check'] = []
            for row in diagnostics['stages'].get('tz', {}).get('result', []):
                for fact in row.get('characteristics', []):
                    doc = engine.document_lookup.get(fact.get('doc_id'), {})
                    quote = normalize(fact.get('quote'))
                    cells = [cell if isinstance(cell, str) else cell['text'] for table in doc.get('tables', []) for line in table['rows'] for cell in line]
                    if quote and quote not in normalize(doc.get('evidence_text', '')):
                        import difflib
                        text = doc.get('evidence_text', '')
                        match = difflib.SequenceMatcher(None, quote, normalize(text)).find_longest_match()
                        latest['tz_evidence_check'].append({'key': row.get('key'), 'name': fact.get('name'), 'quote': fact.get('quote'), 'doc_id': fact.get('doc_id'), 'exact_cell_match': any(quote in normalize(cell) for cell in cells), 'source_near_match': text[max(0,match.b-70):match.b+match.size+70]})
            latest['proposed_items'] = [{'name': item.original_text, 'quantity': item.quantity, 'per_parent': item.metadata.get('quantity_per_parent'), 'supply_kind': item.metadata.get('supply_kind'), 'incomplete': item.metadata.get('analysis_incomplete'), 'facts': effective_item_requirements(item).get('characteristics')} for item in pending]


        latest['steps'] = {name: {key: row.get(key) for key in ('state', 'model', 'usage', 'duration_ms', 'started_at', 'cost_rub', 'actual_cost_rub', 'billed_cache_read_tokens', 'billed_cache_write_tokens', 'reused_from', 'billing_request_id')} for name, row in diagnostics.get('stages', {}).items()}
    from collections import Counter
    from types import SimpleNamespace
    from tenders.analysis_presentation import analysis_issues
    from django.db.models import Max
    latest_ids = TenderComputeJob.objects.filter(tender__status__in=[Tender.NEW, Tender.PUSHED], version__startswith='v2').values('tender_id').annotate(latest_id=Max('pk')).values_list('latest_id', flat=True)
    recent = list(TenderComputeJob.objects.filter(pk__in=latest_ids).values('status', 'diagnostics', 'error', 'tender__purchase_number', 'tender__title'))
    failures = Counter()
    for row in recent:
        details = row['diagnostics'] if isinstance(row['diagnostics'], dict) else {}
        entries = details.get('enrichment', [])
        entries = [entries] if isinstance(entries, dict) else entries
        for entry in entries:
            if isinstance(entry, dict):
                for rejection in (entry.get('extraction') or {}).get('rejections', []):
                    failures[str(rejection.get('reason'))] += 1
    return {'failed_tenders': [{'number': row['tender__purchase_number'], 'title': row['tender__title'], 'issues': analysis_issues(SimpleNamespace(**row)), 'usage': [entry.get('usage') for entry in (row['diagnostics'].get('enrichment') or []) if isinstance(entry, dict)]} for row in recent if row['status'] in {'partial', 'failed'}], 'failure_issue_counts': dict(Counter(issue for row in recent if row['status'] in {'partial', 'failed'} for issue in analysis_issues(SimpleNamespace(**row)))), 'latest_job_status_counts': dict(Counter(row['status'] for row in recent)), 'rejection_counts': dict(failures), 'source_reading_history': source_reading_history(tender), 'tender_number': number, 'national_regime_fields': national_fields, 'read_only': True, 'model_called': False, 'latest_job': latest,
            'document_input_profile': document_input_profile(tender), 'card_route_check': inspect_card_routes(tender), 'pending_count': sum(row['changes'] for row in pending_changes), 'pending_no_change_count': sum(not row['changes'] for row in pending_changes), 'pending_review_summary': pending_changes, 'active_items': items}


def saved_reading_response_shapes(tender):
    from tenders.models import TenderComputeJob
    report = []
    for job in TenderComputeJob.objects.filter(tender=tender).order_by('-pk')[:10]:
        for stage_name, stage in ((job.diagnostics or {}).get('stages') or {}).items():
            if not stage_name.startswith('reading:') or not isinstance(stage, dict):
                continue
            rows = []
            for row in stage.get('result') or []:
                if not isinstance(row, dict):
                    rows.append({'row_type': type(row).__name__})
                    continue
                facts = row.get('facts')
                rows.append({
                    'row_keys': sorted(row),
                    'fact_keys': [sorted(fact) if isinstance(fact, dict) else [type(fact).__name__]
                                  for fact in facts] if isinstance(facts, list) else None,
                    'fact_count': len(facts) if isinstance(facts, list) else None,
                })
            report.append({'job_id': job.pk, 'stage': stage_name, 'state': stage.get('state'),
                           'validation_error': stage.get('validation_error'), 'rows': rows})
    return report


def inspect_binding_request(tender):
    from unittest.mock import patch
    from tenders.models import TenderComputeJob
    from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, document_analysis_sources, assess_quality
    job = TenderComputeJob.objects.filter(tender=tender).latest('pk')
    saved = {name: {key: row.get(key) for key in ('state', 'result', 'error', 'fragment_ids', 'usage')}
             for name, row in job.diagnostics.get('stages', {}).items() if name.startswith('binding:')}
    job.save = lambda **kwargs: None
    engine = GatewayDocumentEnricher(max_cost_rub='3.6558815')
    report = {'saved': {name: {**row, 'result': {'count': len(row.get('result') or []), 'unresolved': [r for r in row.get('result') or [] if r.get('scope') == 'unassigned'][:5]}} for name,row in saved.items()}}
    class Captured(RuntimeError):
        pass
    def capture(job, stage, instruction, task, **kwargs):
        report.update(stage=stage, field_bytes={key:len(json.dumps(value, ensure_ascii=False).encode()) for key,value in task.items()}, inventory_count=len(task['inventory']), block_count=len(task['blocks']),
            block_id_count=len({row['id'] for row in task['blocks']}),
            samples=[{key: row.get(key) for key in ('id', 'text', 'structure', 'table_start')} for row in task['blocks'][:2]],
            instruction=instruction, output_tokens=kwargs['output_tokens'])
        raise Captured()
    with patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Diagnostic called provider')):
        sources = list(document_analysis_sources(tender)[0].values())
        engine.prepare_stages(tender, sources, assess_quality(tender, sources)['documents'])
        engine.read_source_memory(job)
        with patch.object(engine, 'ask_stage', side_effect=capture):
            try:
                engine.bind_source_memory(job)
            except Captured:
                pass
    return report


def probe_binding(number, budget):
    from decimal import Decimal
    from collections import Counter
    from unittest.mock import patch
    from tender_selection.models import Tender, DocumentPreview
    from tender_selection.notification import parse_notification
    from tenders.models import TenderComputeJob
    from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, ingest_source_items
    if not budget.is_finite() or not Decimal('0') < budget <= Decimal('0.5924615'):
        raise ValueError('Probe exceeds remaining approved budget')
    tender = Tender.objects.get(purchase_number=number)
    sources = ingest_source_items(tender)
    docs = parse_notification(tender.notification_raw or {}).get('documents', [])
    cached = set(DocumentPreview.objects.exclude(html='').values_list('url', flat=True))
    docs = [d for d in docs if d.get('url') in cached]
    if not docs:
        raise ValueError('No cached document; no provider call made')
    engine = GatewayDocumentEnricher(max_cost_rub=budget)
    with patch('tender_selection.services.documents_html'):
        engine.prepare_stages(tender, sources, docs)
    if engine.document_images:
        raise ValueError('This isolated probe requires textual sources')
    job = TenderComputeJob.objects.create(tender=tender, version='v2-isolated-binding-probe', diagnostics={'refresh':{}})
    error = None
    try:
        engine.read_source_memory(job)
        engine.bind_source_memory(job)
    except Exception as exc:
        error = str(exc)
    memory = getattr(engine, 'source_memory', None)
    rows = list(memory.assignments.values()) if memory else []
    stages = job.diagnostics.get('stages', {})
    read_ids = {i for n,r in stages.items() if n.startswith('reading:') for i in r.get('fragment_ids', [])}
    bind_ids = {i for n,r in stages.items() if n.startswith('binding:') for i in r.get('fragment_ids', [])}
    def examples(source):
        values = [memory.blocks[r['id']]['text'] for r in rows if source.pk in r.get('source_ids', []) and r['id'] in memory.blocks]
        return [v[:180] for v in values if any(word in v.casefold() for word in ('золот', 'серебр', 'бронз'))][:3]
    print(json.dumps({'binding_probe':True, 'number':number, 'documents':[d.get('name') for d in docs],
        'items':len(sources), 'fragments':len(memory.blocks) if memory else 0, 'reading':job.diagnostics.get('source_reading',{}).get('read',0),
        'assigned':len(rows), 'pending':len(memory.pending_assignments()) if memory else None,
        'scopes':dict(Counter(r['scope'] for r in rows)), 'error':error,
        'per_item':[{'name':s.original_text, 'fragments':sum(s.pk in r.get('source_ids',[]) for r in rows), 'colour_examples':examples(s) if memory else []} for s in sources],
        'unresolved':[{'reason':r.get('reason')} for r in rows if r['scope']=='unassigned'][:10],
        'repeat_fragments':len(read_ids & bind_ids), 'reading_calls':sum(bool(r.get('usage')) for k,r in stages.items() if k.startswith('reading:')),
        'binding_calls':sum(bool(r.get('usage')) for k,r in stages.items() if k.startswith('binding:')),
        'cost_rub':str(engine.cost_rub), 'persisted_writes':False,
        'scope':'deployed TEST reading and binding methods on cached TEST document; no composition or routes'}, ensure_ascii=False), flush=True)



def main():
    import django
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')
    django.setup()
    from django.db import connection, transaction
    number = os.environ['INSPECT_TENDER_NUMBER']
    if len(number) != 19 or not number.isascii() or not number.isdigit():
        raise ValueError('Expected one purchase number')
    if connection.vendor != 'postgresql':
        raise RuntimeError('Live inspection requires PostgreSQL read-only transaction')
    with transaction.atomic():
        if os.environ.get('BINDING_PROBE_BUDGET_RUB'):
            from decimal import Decimal
            probe_binding(number, Decimal(os.environ['BINDING_PROBE_BUDGET_RUB']))
            transaction.set_rollback(True)
            return
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION READ ONLY')
        from tender_selection.models import Tender
        from django.db.models import Q
        import traceback
        targets = Tender.objects.filter(
            Q(purchase_number=number) |
            (Q(estimates__isnull=False) & ~Q(status=Tender.DISMISSED) &
             ~Q(outcome_status__in=(Tender.OUTCOME_DRAFT, Tender.OUTCOME_PENDING)))
        ).distinct().order_by('pk')
        reports = []
        for tender in targets:
            try:
                with transaction.atomic():
                    check = inspect_card_routes(tender)
                reports.append({'number': tender.purchase_number, **check})
            except Exception as error:
                reports.append({'number': tender.purchase_number, 'exception': type(error).__name__,
                    'frames': [{'file': frame.filename, 'line': frame.lineno, 'function': frame.name,
                                'code': frame.line} for frame in traceback.extract_tb(error.__traceback__)]})
        target = Tender.objects.get(purchase_number=number)
        document_metadata = saved_document_metadata(target)
        scout_experiment = document_scout_experiment(target)
        scout_candidates = scout_sample_candidates(number)
        try:
            binding_replay = replay_saved_binding(target)
        except ValueError as error:
            binding_replay = {'available': False, 'reason': str(error)}
        import base64
        original_name = base64.b64decode(os.environ.get('INSPECT_ORIGINAL_DOCUMENT_B64') or '').decode()
        original_document = inspect_original_document(target, original_name)
        audit_code = os.environ.get('ROUTE_AUDIT_CODE')
        if audit_code:
            namespace = {}
            exec(base64.b64decode(audit_code), namespace)
            print(json.dumps({'route_failure_audit': namespace['audit_saved_route_jobs']()}, ensure_ascii=False), flush=True)
        print(json.dumps({'read_only': True, 'model_called': False, 'card_checks': reports,
                          'document_metadata': document_metadata, 'binding_replay': binding_replay,
                          'scout_experiment': scout_experiment, 'scout_candidates': scout_candidates,
                          'original_document': original_document,
                          'reading_response_shapes': saved_reading_response_shapes(target)}, ensure_ascii=False), flush=True)



if __name__ == '__main__':
    main()
