"""Bounded source fragments and durable reading state, independent of AI provider."""
import hashlib
import json

VERSION = 'source-memory-v2'  # Persisted container format; historical references remain readable.
ADDRESS_CONTRACT = 'document-occurrence-v1'
MAX_INPUT_BYTES = 24000
EVIDENCE_PURPOSES = frozenset({'structure', 'tz', 'national_regime', 'delivery', 'conditions'})


def normalize_assignment(row):
    """Accept an explicit singular reference, never infer a product association."""
    if not isinstance(row, dict):
        raise ValueError('Сведения о привязке должны быть записью.')
    row = dict(row)
    if 'source_id' in row:
        reference = row.pop('source_id')
        if reference is None and row.get('scope') in {'global', 'unassigned', 'irrelevant'}:
            references = []
        elif type(reference) is int:
            references = [reference]
        else:
            raise ValueError('Недопустимая ссылка на позицию.')
        if 'source_ids' in row:
            refs = row['source_ids']
            if not isinstance(refs, list) or any(type(ref) is not int for ref in refs) or refs != references:
                raise ValueError('Противоречивые ссылки на позицию.')
        row['source_ids'] = references
    return row


def validate_assignment(row, block, source_ids):
    row = apply_structural_address(normalize_assignment(row), block)
    validate_reading([row], [block], source_ids)
    scope, refs, purposes = row['scope'], row['source_ids'], row.get('purposes')
    if scope != 'item' and refs:
        raise ValueError('Неподтверждённая или общая связь не должна ссылаться на позицию.')
    if scope in {'unassigned', 'irrelevant'} and (not isinstance(row.get('reason'), str) or not row['reason'].strip()):
        raise ValueError('Для неясной или исключённой привязки требуется объяснение.')
    if not isinstance(purposes, list) or any(not isinstance(p, str) or p not in EVIDENCE_PURPOSES for p in purposes):
        raise ValueError('Не определено назначение сведений позиции.')
    if scope in {'item', 'global'} and not purposes:
        raise ValueError('Не определено назначение сведений позиции.')
    if scope == 'irrelevant' and purposes:
        raise ValueError('Исключённые сведения не должны иметь назначения.')
    if 'risk_values' in row:
        from tender_selection.risk_assessment import normalize_inline_risk
        row = normalize_inline_risk(row, block)
    return row


def resolve_assignment_rows(rows, aliases):
    """Resolve only explicit fragment addresses; preserve malformed rows for diagnostics."""
    if not isinstance(rows, list):
        raise ValueError('Не получен список привязок источников.')
    resolved = []
    for row in rows:
        if not isinstance(row, dict):
            resolved.append(row)
            continue
        refs = row.get('ids', [row['id']] if 'id' in row else None)
        if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) for ref in refs):
            resolved.append({**row, 'id': None})
            continue
        if 'id' in row and 'ids' in row and refs != [row['id']]:
            resolved.append({**row, 'id': None})
            continue
        resolved.extend({**row, 'id': aliases.get(ref, ref)} for ref in refs)
    return resolved


def signature(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def size(value):
    return len(json.dumps(value, ensure_ascii=False, default=str).encode())


def text_parts(text, limit=3000):
    """Split at whitespace, retaining every character and a small boundary overlap."""
    while len(text.encode()) > limit:
        end = min(len(text), limit // 4)
        boundary = text.rfind(' ', 0, end)
        end = boundary if boundary > end // 2 else end
        yield text[:end]
        # The previous ending remains available when a condition crosses a boundary.
        text = text[max(1, end - 80):]
    if text:
        yield text


def packets(values, limit=MAX_INPUT_BYTES):
    batch = []
    for value in values:
        if size([value]) > limit:
            raise ValueError('Фрагмент превышает размер задания; требуется разбиение источника.')
        if batch and size(batch + [value]) > limit:
            yield batch
            batch = []
        batch.append(value)
    if batch:
        yield batch


def cell_text(cell):
    return cell if isinstance(cell, str) else str(cell.get('text', ''))


def physical_table_rows(table):
    """Read the actual DOM cells, including empty/image-only and nested tables' addresses."""
    import re

    def cell_content(node):
        result = node.text or ''
        for child in node:
            if child.tag != 'table':
                result += cell_content(child)
            result += child.tail or ''
        return result

    rows = []
    for row in table.xpath('.//tr'):
        if row.xpath('ancestor::table[1]')[0] is not table:
            continue
        cells = []
        for cell in row.xpath('./td | ./th'):
            text = re.sub(r'\s+', ' ', cell_content(cell)).strip()
            spans = {key: max(1, int(cell.get(key, '1') or '1')) for key in ('rowspan', 'colspan')}
            cells.append(text if spans == {'rowspan': 1, 'colspan': 1} else {'text': text, **{k: v for k, v in spans.items() if v != 1}})
        rows.append(cells)
    return rows


def logical_table_rows(rows, address):
    """Resolve merged cells to their original coordinates without inventing new facts."""
    active = {}
    for row_no, row in enumerate(rows, 1):
        slots = {column: cell for column, cell in active.items()
                 if cell['row'] + cell['rowspan'] > row_no}
        active = dict(slots)
        own, column, offset = [], 1, 0
        for index, raw in enumerate(row):
            text = cell_text(raw)
            span = int(raw.get('colspan', 1)) if isinstance(raw, dict) else 1
            height = int(raw.get('rowspan', 1)) if isinstance(raw, dict) else 1
            while any(c in slots for c in range(column, column + span)):
                column += 1
            cell = {'id': signature([address, row_no, column]), 'row': row_no,
                    'column': column, 'rowspan': height, 'colspan': span,
                    'source_index': index, 'start': offset, 'end': offset + len(text),
                    'text': text}
            own.append(cell)
            for c in range(column, column + span):
                slots[c] = cell
                if height > 1:
                    active[c] = cell
            column += span
            offset += len(text) + 3
        inherited = {cell['id']: cell for cell in slots.values() if cell['row'] != row_no}
        yield {'cell_addresses': [{k: v for k, v in cell.items() if k != 'text'} for cell in own],
               'inherited_cells': [{k: v for k, v in cell.items() if k not in {'start', 'end', 'source_index'}}
                                   for cell in inherited.values()]}


def structural_owner(block, inventory):
    """Exact unique label in a physical row (including merged cells) or its heading.
    Ambiguous names and rows containing multiple products remain a model task.
    """
    import unicodedata
    def normalized(value):
        return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().split())
    structure = block.get('structure') or {}
    values = list(structure.get('nearby_cells') or [])
    values += [cell.get('text', '') for cell in structure.get('inherited_cells', [])]
    values += [cell_text(cell) for cell in (block.get('table_context') or {}).get('row_cells', [])]
    if not values:
        values = (structure.get('headings') or [])[-1:]
    names = {normalized(value) for value in values if normalized(value)}
    matches = {item['source_id'] for item in inventory
               if item.get('label') and normalized(item['label']) in names}
    return next(iter(matches)) if len(matches) == 1 else None


def apply_structural_address(row, block):
    """A known row owner is not a model guess. Relevance and general terms remain separate."""
    owner = block.get('owner_source_id')
    if owner is None or row.get('scope') == 'irrelevant':
        return row
    purposes = row.get('purposes')
    if not isinstance(purposes, list) or not set(purposes).intersection({'tz', 'structure', 'national_regime'}):
        return row
    if row.get('scope') == 'item' and row.get('source_ids') == [owner]:
        return row
    return {**row, 'scope': 'item', 'source_ids': [owner],
            'reason': 'Точная уникальная позиция в структуре исходной таблицы или раздела.'}


def document_blocks(documents, images=()):
    """Keep content addresses; a changed document invalidates its dependent reading."""
    from lxml import html
    blocks = []
    for doc_id, doc in documents.items():
        version = signature([doc.get('source_html'), doc.get('evidence_text'), doc.get('tables'), [signature(images[i - 1]) for i in doc.get('image_indexes', [])]])
        root = html.fragment_fromstring(doc.get('source_html') or '<div/>', create_parent='div')
        entries, section, paragraph_no, table_no = [], '', 0, 0
        table_contexts, structures, headings, table_rows = {}, {}, [], {}
        # The compact text payload trims empty cells. Use DOM topology for the physical
        # addresses, so an image in an otherwise empty final cell has a real parent.
        physical = root.xpath('.//table')
        tables = [{'rows': physical_table_rows(table)} for table in physical] if physical else doc.get('tables', [])
        visited_tables = set()
        def add_table(number, heading):
            visited_tables.add(number)
            rows = tables[number - 1].get('rows', [])
            layout = logical_table_rows(rows, [doc['url'], version, number])
            def compact(row):
                # Keep physical cells in the layout; preserve the exact prior text format.
                row = list(row)
                while row and row[-1] == '':
                    row.pop()
                return row
            header = [compact(rows[0])] if rows else []
            for row_no, (physical_row, cell_layout) in enumerate(zip(rows, layout), 1):
                row = compact(physical_row)
                location = f'{heading} / Таблица {number}, строка {row_no}'
                table_contexts[location] = {'table_start': header, 'row_cells': row}
                structures[location] = {'headings': [label for _, label in headings], 'table': number, 'row': row_no, **cell_layout}
                table_rows[number, row_no] = structures[location]
                if any(cell_text(cell) for cell in row):
                    entries.append(('table', location, ' | '.join(cell_text(cell) for cell in row)))
        for node in root.xpath('.//p[not(ancestor::table)] | .//li[not(ancestor::table) and not(.//p)] | .//h1[not(ancestor::table)] | .//h2[not(ancestor::table)] | .//h3[not(ancestor::table)] | .//h4[not(ancestor::table)] | .//table[not(ancestor::table)]'):
            if node.tag == 'table':
                table_no = physical.index(node) + 1 if physical else table_no + 1
                if table_no <= len(tables):
                    add_table(table_no, section)
                    if physical:
                        for nested in node.xpath('.//table'):
                            add_table(physical.index(nested) + 1, section)
                continue
            text = ' '.join(node.itertext()).strip()
            level = int(node.tag[1]) if node.tag in {'h1', 'h2', 'h3', 'h4'} else int(node.get('data-outline-level')) if node.get('data-outline-level', '').isdigit() else None
            if level is not None:
                headings = [(depth, label) for depth, label in headings if depth < level] + [(level, text)]
                section = text[:160]
            if text:
                paragraph_no += 1
                location = f'{section} / Абзац {paragraph_no}'
                structures[location] = {'headings': [label for _, label in headings]}
                entries.append(('paragraph', location, text))
        outside = ' '.join(root.xpath('.//text()[not(ancestor::p or ancestor::li or ancestor::h1 or ancestor::h2 or ancestor::h3 or ancestor::h4 or ancestor::table)]')).strip()
        if entries and outside:
            entries.append(('paragraph', 'Прочий текст документа', outside))
        if not entries and doc.get('text'):
            entries.append(('paragraph', 'Абзац 1', doc['text']))
        for number in range(1, len(tables) + 1):
            if number not in visited_tables:
                add_table(number, section)
        for kind, location, text in entries:
            parts = [text] if kind == 'table' else text_parts(text)
            for part, fragment in enumerate(parts, 1):
                anchor = signature([doc['url'], kind, location, part])
                blocks.append({'id': anchor, 'version': version, 'doc_id': doc_id, 'location': f'{location}, часть {part}', 'text': fragment, 'structure': structures.get(location, {}), **({'table_context': table_contexts[location]} if location in table_contexts else {})})
        image_indexes = doc.get('image_indexes', [])
        image_contexts = doc.get('image_contexts', [])
        pages = doc.get('visual_pages', [])
        for offset, image_no in enumerate(image_indexes):
            location = f'Изображение {image_no}'
            if len(pages) == len(image_indexes):
                location = f'Страница {pages[offset]} / {location}'
            context = dict(image_contexts[offset]) if len(image_contexts) == len(image_indexes) else {}
            layout = table_rows.get((context.get('table'), context.get('row')), {})
            context = {**layout, **context}
            for cell in layout.get('cell_addresses', []):
                if cell['source_index'] == context.get('cell_index'):
                    context['containing_cell_id'] = cell['id']
            blocks.append({'id': signature([doc['url'], 'image', offset, signature(images[image_no - 1])]), 'doc_id': doc_id,
                'version': version, 'location': location, 'image_index': image_no,
                'image_digest': signature(images[image_no - 1]), 'text': '', 'structure': context})
    return blocks


def normalize_reading_scope(row, source_ids):
    """An unknown association is unresolved evidence, not an invented item link."""
    if not isinstance(row, dict) or row.get('scope') != 'item':
        return row
    refs = row.get('source_ids')
    if not isinstance(refs, list) or not refs or any(type(ref) is not int or ref not in source_ids for ref in refs):
        return {**row, 'scope': 'unassigned', 'source_ids': [],
                'reason': 'Связь с конкретной позицией не подтверждена; сохранены исходные сведения.'}
    return row


def resolve_reading_rows(rows, aliases, blocks, source_ids):
    """One boundary for accepted AI address shapes and source-backed text evidence."""
    resolved = []
    for row in resolve_assignment_rows(rows, aliases):
        if not isinstance(row, dict):
            resolved.append(row)
            continue
        record = normalize_assignment({key: value for key, value in row.items() if key != 'ids'})
        block = blocks.get(record.get('id'))
        if block is not None and not block.get('image_index'):
            record['facts'] = [] if record.get('scope') == 'irrelevant' else [{'quote': block['text']}]
        if block is not None and 'risk_values' in record:
            from tender_selection.risk_assessment import normalize_inline_risk
            record = normalize_inline_risk(record, block)
        resolved.append(normalize_reading_scope(apply_structural_address(record, block or {}), source_ids))
    return resolved


def validate_reading(rows, blocks, source_ids):
    if not isinstance(rows, list):
        raise ValueError('Не получено состояние прочитанных фрагментов.')
    expected = {block['id'] for block in blocks}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or row['id'] not in expected or row['id'] in seen:
            raise ValueError('Ответ чтения содержит лишний или повторный фрагмент.')
        seen.add(row['id'])
        refs = row.get('source_ids')
        if not isinstance(refs, list) or any(type(ref) is not int or ref not in source_ids for ref in refs):
            raise ValueError('Фрагмент связан с неизвестной позицией.')
        if not isinstance(row.get('scope'), str) or row['scope'] not in {'item', 'global', 'unassigned', 'irrelevant'}:
            raise ValueError('Не определена область применения фрагмента.')
        if row['scope'] == 'item' and not refs:
            raise ValueError('Не указана позиция для требования.')
        if row['scope'] == 'irrelevant' and (not isinstance(row.get('reason'), str) or not row['reason'].strip()):
            raise ValueError('Исключение фрагмента не объяснено.')
    if seen != expected:
        raise ValueError('Часть фрагментов пропущена при чтении.')
    return rows


def validate_extracted_facts(rows, blocks):
    by_id = {block['id']: block for block in blocks}
    normalize = lambda text: ' '.join(str(text).casefold().split())
    for row in rows:
        facts = row.get('facts')
        if not isinstance(facts, list) or (row['scope'] != 'irrelevant' and not facts):
            raise ValueError('Не получены факты источника; исходный блок остаётся необработанным.')
        block = by_id[row['id']]
        for fact in facts:
            if not isinstance(fact, dict) or not isinstance(fact.get('quote'), str) or not fact['quote'].strip():
                raise ValueError('Факт не связан с исходной цитатой.')
            if not block.get('image_index') and normalize(fact['quote']) not in normalize(block['text']):
                raise ValueError('Цитата факта отсутствует в исходном блоке.')


class SourceMemory:
    """Read source content once; retain occurrences separately from applicability."""
    def __init__(self, blocks, inventory, model, source_versions=None):
        self.blocks = {}
        for block in blocks:
            # Reconstructing a persisted node must keep its original physical address.
            # The constructor also accepts its raw parser representation.
            if block.get('content_id') is not None and block.get('occurrences'):
                if len(block['occurrences']) != 1:
                    raise ValueError('Структурный адрес должен иметь одно исходное место.')
                occurrence = block['occurrences'][0]
                # A caller may supply the canonical node or explicitly unwrap
                # its occurrence. The outer source revision is authoritative:
                # changing it must invalidate the old address, not restore it.
                prior_identity = signature([ADDRESS_CONTRACT, occurrence['id'], occurrence.get('version')])
                if block['id'] not in {prior_identity, occurrence['id']}:
                    raise ValueError('Неверный адрес сохранённого узла документа.')
                block = {**occurrence, **block, 'id': occurrence['id']}
            # Content identity is a reading-cache key only. Applicability belongs to a location.
            content_id = signature([block.get('text'), block.get('table_context'), block.get('image_digest'), bool(block.get('image_index'))])
            identity = signature([ADDRESS_CONTRACT, block['id'], block.get('version')])
            occurrence = {key: value for key, value in block.items() if key not in {'text', 'occurrences', 'content_id', 'owner_source_id'}}
            if identity in self.blocks:
                raise ValueError('Повторный адрес исходного документа.')
            self.blocks[identity] = {**block, 'id': identity, 'content_id': content_id,
                                     'owner_source_id': structural_owner(block, inventory), 'occurrences': [occurrence]}
        # A single compact inventory, never blocks × inventory pages.
        self.pages = [inventory]
        self.page_keys = [signature([VERSION, model, inventory, source_versions or {}])]
        # One current record per fragment. Assignment marks contain policy IDs only.
        # The initial reading metadata is immutable audit history, not a second address.
        self.records = {}
        self.inventory = inventory
        self.assignment_policy = None
        self._assignment_policies = {}
        self._reading_history = {}

    @staticmethod
    def _metadata(row):
        return {field: value for field, value in row.items() if field != 'facts'}

    def initial_reading(self, key):
        """Historical first-pass classification; never used for current applicability."""
        return self._reading_history.get(key, self._metadata(self.records[key]))

    def assignment_for(self, key):
        if key not in self._assignment_policies or key not in self.records:
            return None
        return self._metadata(self.records[key])

    def assignment_policy_for(self, key):
        return self._assignment_policies.get(key)

    def is_assigned(self, key):
        return key in self._assignment_policies

    @property
    def assignments(self):
        """Compatibility projection of canonical records, not another mutable store."""
        return {key: self.assignment_for(key) for key in self._assignment_policies
                if key in self.records}

    def clear_assignment_marks(self):
        """Reset replay progress without altering extracted evidence or its address."""
        self._assignment_policies.clear()

    def _apply_assignment(self, key, row, policy):
        # Replace applicability, never append or merge in the previous product address.
        record = self.records[key]
        self.records[key] = {**row, **({'facts': record['facts']} if 'facts' in record else {})}
        self._assignment_policies[key] = policy

    def restore(self, state):
        if state.get('storage') == 'documents' or state.get('version') != VERSION:
            return
        source_ids = {row['source_id'] for row in self.inventory}
        for saved_key, row in state.get('records', {}).items():
            identity = row.get('id')
            block = self.blocks.get(identity)
            if block is None or state.get('fragments', {}).get(identity) != block:
                continue
            key = self.key(identity, self.page_keys[0])
            if key in self.records:
                continue
            original = state.get('reading_history', {}).get(saved_key, self._metadata(row))
            row = normalize_reading_scope(apply_structural_address(row, block), source_ids)
            try:
                validate_reading([row], [block], source_ids)
                # Old exact-key snapshots may predate extracted facts; changed inputs
                # are reusable only with verified evidence.
                if key != saved_key or 'facts' in row:
                    validate_extracted_facts([row], [block])
            except ValueError:
                continue
            self.records[key] = row
            self._reading_history.setdefault(key, original)

        policy = state.get('assignment_policy')
        if policy is not None and self.assignment_policy is None:
            self.assignment_policy = policy
        for saved_key, row in state.get('assignments', {}).items():
            identity = row.get('id')
            block = self.blocks.get(identity)
            if block is None or state.get('fragments', {}).get(identity) != block:
                continue
            key = self.key(identity, self.page_keys[0])
            if key not in self.records or self.is_assigned(key):
                continue
            normalized = normalize_reading_scope(row, source_ids)
            try:
                normalized = validate_assignment(normalized, block, source_ids)
            except ValueError:
                continue
            # A removed product must not revive the earlier reading's product ID.
            if normalized.get('scope') != row.get('scope') or normalized.get('source_ids') != row.get('source_ids'):
                record = self.records[key]
                self.records[key] = {**normalized, **({'facts': record['facts']} if 'facts' in record else {})}
                continue
            self._apply_assignment(key, normalized,
                                   state.get('assignment_policies', {}).get(saved_key, policy))

    def key(self, block_id, page_key):
        block = self.blocks[block_id]
        return signature([block_id, page_key, [(o.get('doc_id'), o.get('version')) for o in block['occurrences']]])

    def pending(self, limit=None):
        page, page_key = self.pages[0], self.page_keys[0]
        missing = (block for block in self.blocks.values() if self.key(block['id'], page_key) not in self.records)
        for batch in packets(missing, limit) if limit is not None else [list(missing)]:
            if batch:
                yield page, page_key, batch

    def save(self, rows, blocks, page, page_key):
        by_id = {block['id']: block for block in blocks}
        rows = [apply_structural_address(row, by_id.get(row.get('id'), {})) if isinstance(row, dict) else row for row in rows]
        validate_reading(rows, blocks, {source['source_id'] for source in page})
        for row in rows:
            key = self.key(row['id'], page_key)
            if key not in self.records:
                self.records[key] = row
                self._reading_history.setdefault(key, self._metadata(row))

    def binding_complete(self):
        return (len(self.records) == len(self.blocks) and not self.pending_assignments()
                and all(row.get('scope') != 'unassigned' for row in self.records.values()))

    def snapshot(self):
        current = {self.key(block_id, self.page_keys[0]) for block_id in self.blocks}
        records = {key: row for key, row in self.records.items() if key in current}
        return {'version': VERSION, 'fragments': self.blocks, 'source_map': getattr(self, 'source_map', {}),
            'records': records, 'total': len(current), 'read': len(records),
            'complete': len(current) == len(records), 'sources': len(self.blocks),
            'address_contract': ADDRESS_CONTRACT, 'binding_complete': self.binding_complete(),
            'assignment_policy': self.assignment_policy, 'assignments': self.assignments,
            'assignment_policies': dict(self._assignment_policies),
            'reading_history': dict(self._reading_history)}

    def begin_assignment(self, policy):
        previous = self._assignment_policies
        self.assignment_policy = signature([ADDRESS_CONTRACT, policy])
        self._assignment_policies = {}
        source_ids = {row['source_id'] for row in self.inventory}
        for identity, block in self.blocks.items():
            key = self.key(identity, self.page_keys[0])
            row = self.records.get(key)
            if not row:
                continue
            # Verified current item/global addresses survive a policy change.
            # Unknown addresses are reconsidered under a different policy.
            if row.get('scope') not in {'item', 'global'} and (
                    key not in previous or previous[key] != self.assignment_policy):
                continue
            try:
                binding = validate_assignment(self._metadata(row), block, source_ids)
            except ValueError:
                continue
            self._apply_assignment(key, binding, previous.get(key) or self.assignment_policy)

    def pending_assignments(self):
        return [block for identity, block in self.blocks.items()
                if self.key(identity, self.page_keys[0]) in self.records
                and self.records[self.key(identity, self.page_keys[0])].get('scope') != 'irrelevant'
                and not self.is_assigned(self.key(identity, self.page_keys[0]))]

    def assign(self, rows, blocks):
        if not isinstance(rows, list):
            raise ValueError('Не получен список привязок источников.')
        expected = {block['id']: block for block in blocks}
        grouped, errors = {}, []
        for row in rows:
            identity = row.get('id') if isinstance(row, dict) else None
            if not isinstance(identity, str) or identity not in expected:
                errors.append('Ответ содержит неизвестный фрагмент.')
                continue
            grouped.setdefault(identity, []).append(row)
        source_ids = {row['source_id'] for row in self.inventory}
        for identity, block in expected.items():
            variants = grouped.get(identity, [])
            if len(variants) != 1:
                errors.append(f'{identity}: фрагмент пропущен или повторён.')
                continue
            try:
                row = validate_assignment(variants[0], block, source_ids)
                key = self.key(identity, self.page_keys[0])
                if key not in self.records:
                    raise ValueError('Источник ещё не обработан.')
                # Preserve the current policy for an identical confirmed binding.
                existing = self.assignment_for(key)
                policy = self.assignment_policy_for(key) if existing == row else self.assignment_policy
                self._apply_assignment(key, row, policy)
            except ValueError as exc:
                errors.append(f'{identity}: {exc}')
        if errors:
            raise ValueError(' '.join(errors))

    def relevant(self, source_ids, purpose=None):
        for block_id, block in self.blocks.items():
            key = self.key(block_id, self.page_keys[0])
            row = self.records.get(key)
            if not row or (self.assignment_policy is not None and not self.is_assigned(key)):
                continue
            if row['scope'] not in {'item', 'global'}:
                continue
            if row['scope'] == 'global' and row['source_ids']:
                continue
            if purpose is not None and purpose not in row.get('purposes', []):
                continue
            if row['scope'] == 'global' or set(row['source_ids']).intersection(source_ids):
                yield block

    def context(self, source_ids, purpose=None):
        """Only verified extracted facts; originals remain addressable by block ID."""
        for block in self.relevant(source_ids, purpose):
            row = self.records.get(self.key(block['id'], self.page_keys[0]))
            if not row:
                raise ValueError('Источник ещё не обработан; факты не готовы.')
            yield {'fragment_id': block['id'], 'doc_id': block['doc_id'], 'section': block['location'],
                   'scope': row['scope'], 'source_ids': row['source_ids'],
                   'facts': row.get('facts', []), 'occurrences': [{key: value for key, value in occurrence.items() if key in {'doc_id', 'location', 'structure'}} for occurrence in block['occurrences']]}


def token_bound(value):
    """UTF-8 byte upper bound, not an advertised exact provider token count."""
    return len(json.dumps(value, ensure_ascii=False, default=str).encode())


def request_input_bound(prompt, shared_context='', *, image_tokens=0, context_bound=None):
    """The same conservative full request accounting for planning and sending."""
    prefix = context_bound if context_bound else len(shared_context.encode('utf-8')) + image_tokens
    return prefix + len(prompt.encode('utf-8')) + 4096


def plan_packets(values, fits):
    """Greedy atomic packets sized by the full request, never by product count."""
    batch = []
    for value in values:
        if batch and not fits(batch + [value]):
            yield batch
            batch = []
        if not fits([value]):
            raise ValueError('Один связанный блок не помещается в доступный контекст/бюджет.')
        batch.append(value)
    if batch:
        yield batch

class RequestLimits:
    """Provider limits and an uncached reservation; no token count claimed as exact."""
    def __init__(self, model, remaining, output_limit):
        from django.conf import settings
        from .gateway_budget import model_catalog
        override = getattr(settings, 'CALCULATION_V2_CONTEXT_LIMITS', {}).get(model)
        row = override or next((entry for entry in model_catalog() if entry['id'] == model), {})
        self.input_limit = row.get('max_input_tokens')
        self.output_limit = min(output_limit, row.get('max_output_tokens') or output_limit)
        if not isinstance(self.input_limit, int) or self.input_limit <= 0:
            raise ValueError('Шлюз не сообщил размер контекста модели; задание сохранено для продолжения.')
        self.model, self.remaining = model, remaining

    def fits(self, input_tokens, output_tokens):
        if output_tokens <= 0 or output_tokens > self.output_limit or input_tokens + output_tokens > self.input_limit:
            return False
        if self.remaining is None:
            return True
        from decimal import Decimal
        from .gateway_budget import spend_rub
        cost = spend_rub({'prompt_tokens': input_tokens, 'completion_tokens': output_tokens}, self.model)
        return cost is not None and Decimal(str(cost)) * Decimal('1.25') <= self.remaining

    def available_output(self, input_tokens, requested):
        """Respect the provider's actual limit; monetary ceilings are opt-in."""
        high = max(0, min(requested, self.output_limit, self.input_limit - input_tokens))
        if self.remaining is None:
            return high
        low = 0
        while low < high:
            middle = (low + high + 1) // 2
            if self.fits(input_tokens, middle):
                low = middle
            else:
                high = middle - 1
        return low
