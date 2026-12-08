import json
from unittest.mock import patch
from django.test import SimpleTestCase, TestCase, override_settings
from tender_selection.models import DocumentPreview, Tender
from .models import TenderComputeJob, TenderSourceItem
from .calculation_v2_pipeline import GatewayDocumentEnricher
from .source_memory import SourceMemory, document_blocks, packets, size, validate_reading, resolve_reading_rows, MAX_INPUT_BYTES


class SourceMemoryTests(SimpleTestCase):
    def test_large_text_is_bounded_and_changed_document_does_not_reuse_stale_reading(self):
        docs = {1: {'url': 'one', 'text': '≥ 10 мм. ' * 5000, 'evidence_text': 'version1', 'tables': []},
                2: {'url': 'two', 'text': 'Не более 20 шт.', 'evidence_text': 'stable', 'tables': []}}
        blocks = document_blocks(docs)
        self.assertTrue(all(size(batch) < MAX_INPUT_BYTES for batch in packets(blocks, 6500)))
        self.assertTrue(any('≥ 10 мм.' in block['text'] for block in blocks))
        memory = SourceMemory(blocks, [{'source_id': 1}], 'model')
        for page, key, batch in list(memory.pending()):
            memory.save([{'id': block['id'], 'scope': 'item', 'source_ids': [1]} for block in batch], batch, page, key)
        docs[1]['evidence_text'] = 'version2'
        changed = SourceMemory(document_blocks(docs), [{'source_id': 1}], 'model')
        changed.restore(memory.snapshot())
        missing = [block for _, _, batch in changed.pending() for block in batch]
        self.assertTrue(missing)
        self.assertTrue(all(block['doc_id'] == 1 for block in missing))

    def test_skipped_or_unbound_blocks_are_not_marked_read(self):
        block = {'id': 'a'}
        with self.assertRaises(ValueError):
            validate_reading([], [block], {1})
        with self.assertRaises(ValueError):
            validate_reading([{'id': 'a', 'scope': 'item', 'source_ids': [2]}], [block], {1})

    def test_reading_boundary_normalizes_supported_shapes_and_preserves_visual_evidence(self):
        blocks = {
            'text': {'id': 'text', 'text': 'Точный исходный текст'},
            'image': {'id': 'image', 'text': '', 'image_index': 1},
        }
        rows = resolve_reading_rows([
            {'id': 't', 'scope': 'item', 'source_id': 1},
            {'ids': ['i'], 'scope': 'unassigned', 'source_ids': [], 'reason': 'Связь неясна',
             'facts': [{'quote': 'Текст с изображения'}]},
        ], {'t': 'text', 'i': 'image'}, blocks, {1})
        self.assertEqual(rows[0]['source_ids'], [1])
        self.assertEqual(rows[0]['facts'], [{'quote': 'Точный исходный текст'}])
        self.assertEqual(rows[1]['facts'], [{'quote': 'Текст с изображения'}])

        malformed = resolve_reading_rows([
            {'id': 't', 'ids': ['i'], 'scope': 'global', 'source_ids': []},
        ], {'t': 'text', 'i': 'image'}, blocks, {1})
        with self.assertRaisesRegex(ValueError, 'лишний или повторный фрагмент'):
            validate_reading(malformed, [blocks['text']], {1})


@override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 12000, 'max_output_tokens': 8192}})
class SourceMemoryPipelineTests(TestCase):
    def setUp(self):
        self.tender = Tender.objects.create(purchase_number='memory-proof', notification_raw={'source': {}})
        self.source = TenderSourceItem.objects.create(tender=self.tender, source_key='notice:0', original_text='Изделие', quantity=1, unit='шт')
        self.documents = [{'url': 'https://zakupki.gov.ru/spec', 'name': 'ТЗ'}]
        DocumentPreview.objects.create(url=self.documents[0]['url'], kind='docx', html=''.join(f'<p>Требование {i}: ≥ {i} мм</p>' for i in range(30)))

    def engine(self):
        engine = GatewayDocumentEnricher(max_cost_rub='10')
        with patch('tender_selection.services.documents_html'):
            engine.prepare_stages(self.tender, [self.source], self.documents)
        return engine

    @patch('tender_selection.services._publish_intake', side_effect=lambda job: job.save())
    def test_interruption_resumes_and_unchanged_repeat_calls_no_model(self, publish):
        from .services import TenderAIError
        first = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        calls = []
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            calls.append([block['id'] for block in task['blocks']])
            if len(calls) == 2:
                raise TenderAIError('Interruption')
            rows = [{'id': block['id'], 'scope': 'item', 'source_ids': [self.source.pk], 'facts': [{'quote': block['text']}]} for block in task['blocks']]
            return {'items': rows}, {'prompt_tokens': 1000, 'completion_tokens': 100}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            with self.assertRaises(TenderAIError):
                self.engine().read_source_memory(first)
        first.refresh_from_db()
        saved = {row['id'] for row in first.diagnostics['source_reading']['records'].values()}
        self.assertTrue(saved)
        self.assertFalse(first.diagnostics['source_reading']['complete'])
        self.assertTrue(any(float(stage.get('cost_rub') or 0) > 0 for stage in first.diagnostics['stages'].values()))
        calls.clear()
        second = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def rest(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            ids = [block['id'] for block in task['blocks']]
            self.assertFalse(saved.intersection(ids))
            calls.append(ids)
            return {'items': [{'id': block['id'], 'scope': 'item', 'source_ids': [self.source.pk], 'facts': [{'quote': block['text']}]} for block in task['blocks']]}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=rest):
            self.engine().read_source_memory(second)
        self.assertTrue(second.diagnostics['source_reading']['complete'])
        third = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')) as gateway:
            self.engine().read_source_memory(third)
        gateway.assert_not_called()
        self.assertTrue(third.diagnostics['source_reading']['complete'])

    def test_table_row_text_is_not_resent_as_cells_and_its_own_header(self):
        text = 'Исходный текст ячейки'
        preview = DocumentPreview.objects.get(url=self.documents[0]['url'])
        preview.html = f'<table><tr><td colspan="2">{text}</td></tr></table>'
        preview.save(update_fields=['html'])
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            wire = json.dumps(task, ensure_ascii=False)
            self.assertEqual(wire.count(text), 1)
            block = task['blocks'][0]
            self.assertNotIn('table_start', block['table_context'])
            self.assertEqual(block['table_context']['cell_spans'][0]['colspan'], 2)
            return {'items': [{'ids': [block['id']], 'scope': 'global', 'source_ids': [], 'reason': 'Требование'}]}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            self.engine().read_source_memory(job)
        self.assertTrue(job.diagnostics['source_reading']['complete'])

    def test_saved_unlinked_paid_rows_are_repaired_without_another_model_call(self):
        engine = self.engine()
        old_memory = SourceMemory(document_blocks(engine.document_lookup, engine.document_images),
                                  [{'source_id': self.source.pk}], engine.model)
        rows = [{'id': block['id'], 'scope': 'item', 'source_ids': [],
                 'facts': [{'quote': block['text']}]} for block in old_memory.blocks.values()]
        TenderComputeJob.objects.create(tender=self.tender, diagnostics={'source_reading': old_memory.snapshot(),
            'stages': {'reading:paid': {'state': 'pending_validation', 'result': rows}}})
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid content repeated')) as gateway:
            self.engine().read_source_memory(job)
        gateway.assert_not_called()
        self.assertEqual(job.diagnostics['source_reading']['read'], 30)
        self.assertTrue(job.diagnostics['source_reading']['complete'])

    def test_missing_item_link_is_retained_as_unassigned_without_repeating_reading(self):
        engine = self.engine()
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            return {'items': [{'ids': [block['id'] for block in task['blocks']], 'scope': 'item',
                               'source_ids': [], 'reason': 'Требования без подтверждённой привязки'}]}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
        self.assertTrue(job.diagnostics['source_reading']['complete'])
        self.assertTrue(all(row['scope'] == 'unassigned' for row in engine.source_memory.snapshot()['records'].values()))

    def test_grouped_references_attach_exact_originals_without_model_copying_text(self):
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            return {'items': [{'ids': [block['id'] for block in task['blocks']], 'scope': 'item',
                               'source_ids': [self.source.pk], 'reason': 'Требования товара'}]}, {}
        engine = self.engine()
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
        self.assertTrue(job.diagnostics['source_reading']['complete'])
        for row in engine.source_memory.snapshot()['records'].values():
            self.assertEqual(row['facts'], [{'quote': engine.source_memory.blocks[row['id']]['text']}])

    def test_single_reference_attaches_exact_original_without_model_copying_text(self):
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            return {'items': [{'id': block['id'], 'scope': 'item', 'source_id': self.source.pk,
                               'reason': 'Требование товара'} for block in task['blocks']]}, {}
        engine = self.engine()
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
        self.assertTrue(job.diagnostics['source_reading']['complete'])
        for row in engine.source_memory.snapshot()['records'].values():
            self.assertEqual(row['facts'], [{'quote': engine.source_memory.blocks[row['id']]['text']}])

    def test_partial_reading_continues_without_repeating_confirmed_sources(self):
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        confirmed = set()
        calls = []
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            blocks = task['blocks']
            self.assertTrue(all('occurrences' not in block and 'version' not in block for block in blocks))
            self.assertFalse(confirmed.intersection(block['text'] for block in blocks))
            self.assertTrue(all(len(block['id']) < 8 for block in blocks))
            selected = blocks[:1] if not calls else blocks
            rows = [{'id': block['id'], 'scope': 'item', 'source_ids': [self.source.pk],
                     'facts': [{'quote': block['text']}]} for block in selected]
            confirmed.update(block['text'] for block in selected)
            calls.append(len(blocks))
            return {'items': rows}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            self.engine().read_source_memory(job)
        self.assertGreater(len(calls), 1)
        self.assertTrue(job.diagnostics['source_reading']['complete'])
        self.assertEqual(len(confirmed), 30)
        self.assertFalse(job.diagnostics.get('analysis_gaps'))

    @override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True, CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 30000, 'max_output_tokens': 32000}})
    def test_large_route_batches_persist_before_interruption_and_are_not_requested_again(self):
        from .models import ProcessDefinition, ComponentRoutePlan
        from .calculation_v2_pipeline import GatewayBatchRouter, route_tender_batch
        from .services import TenderAIError
        process = ProcessDefinition.objects.create(name='Изготовление', role='production')
        for i in range(20):
            TenderSourceItem.objects.create(tender=self.tender, source_key=f'extra:{i}', original_text=f'Изделие {i}', quantity=1,
                requirements={'characteristics': [{'name': 'Описание', 'value': 'A' * 1800}]})
        job = TenderComputeJob.objects.create(tender=self.tender)
        requested = []
        def answer(prompt, **kwargs):
            self.assertLessEqual(len((prompt + kwargs['shared_context']).encode()) + 4096, 30000)
            items = json.loads(prompt.rsplit('\n', 1)[1])['items']
            requested.append({item['component_id'] for item in items})
            if len(requested) == 2:
                raise TenderAIError('Interruption')
            return {'items': [{'component_id': item['component_id'], 'process_ids': [process.pk], 'confidence': 1, 'reason': 'Готовое изделие'} for item in items]}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            with self.assertRaises(TenderAIError):
                route_tender_batch(job, GatewayBatchRouter(max_cost_rub=10))
        saved = set(ComponentRoutePlan.objects.filter(component__commercial_item__tender=self.tender).values_list('component_id', flat=True))
        self.assertTrue(saved)
        requested.clear()
        def remaining(prompt, **kwargs):
            items = json.loads(prompt.rsplit('\n', 1)[1])['items']
            self.assertFalse(saved.intersection(item['component_id'] for item in items))
            return {'items': [{'component_id': item['component_id'], 'process_ids': [process.pk], 'confidence': 1, 'reason': 'Готовое изделие'} for item in items]}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=remaining):
            decisions = route_tender_batch(job, GatewayBatchRouter(max_cost_rub=10))
        self.assertEqual(len(decisions), 21)

class AddressedContextTests(SimpleTestCase):
    def test_inventory_size_never_multiplies_source_reading_and_occurrences_survive(self):
        for count in (1, 90, 1000):
            inventory = [{'source_id': i, 'label': 'Изделие ' + str(i)} for i in range(count)]
            blocks = [{'id': 'a', 'version': 'v', 'doc_id': 1, 'location': 'строка 1', 'text': 'Цвет: синий'},
                      {'id': 'b', 'version': 'v', 'doc_id': 2, 'location': 'строка 2', 'text': 'Цвет: синий'}]
            memory = SourceMemory(blocks, inventory, 'model')
            pending = [block for _, _, batch in memory.pending() for block in batch]
            self.assertEqual(len(pending), 2)
            self.assertEqual(len({block['content_id'] for block in pending}), 1)
            self.assertEqual(len({block['id'] for block in pending}), 2)
            self.assertTrue(all(len(block['occurrences']) == 1 for block in pending))
            self.assertEqual(memory.snapshot()['total'], 2)

    def test_merged_rows_and_identical_images_have_separate_product_addresses(self):
        # Two real document locations may carry the same image or requirement.
        rows = [['Товар', 'Требования'], [{'text': 'Блокнот', 'rowspan': 2}, 'Формат А5'],
                ['80 листов'], [{'text': 'Ежедневник', 'rowspan': 2}, 'Формат А5'], ['80 листов']]
        docs = {1: {'url': 'spec', 'tables': [{'rows': rows}],
                    'image_indexes': [1, 2], 'image_contexts': [
                        {'table': 1, 'row': 3, 'cell_index': 0, 'nearby_cells': ['80 листов']},
                        {'table': 1, 'row': 5, 'cell_index': 0, 'nearby_cells': ['80 листов']}]}}
        memory = SourceMemory(document_blocks(docs, ['same-image', 'same-image']),
                              [{'source_id': 1345, 'label': 'Блокнот'}, {'source_id': 1346, 'label': 'Ежедневник'}], 'model')
        blocks = list(memory.blocks.values())
        images = [block for block in blocks if block.get('image_index')]
        self.assertEqual([block['owner_source_id'] for block in images], [1345, 1346])
        self.assertEqual(images[0]['content_id'], images[1]['content_id'])
        self.assertNotEqual(images[0]['id'], images[1]['id'])
        for block, owner in zip(images, [1345, 1346]):
            self.assertTrue(block['structure']['containing_cell_id'])
            self.assertEqual(block['structure']['inherited_cells'][0]['text'], 'Блокнот' if owner == 1345 else 'Ежедневник')
        for page, key, batch in memory.pending():
            memory.save([{'id': b['id'], 'scope': 'global', 'source_ids': [], 'purposes': ['tz'],
                          'facts': [{'quote': b['text'] or 'Синяя обложка'}]} for b in batch], batch, page, key)
        memory.begin_assignment({'inventory': [1345, 1346]})
        for owner, image in zip([1345, 1346], images):
            key = memory.key(image['id'], memory.page_keys[0])
            self.assertEqual(memory.records[key]['source_ids'], [owner])
            visible = {b['fragment_id'] for b in memory.context({owner}, 'tz')}
            self.assertIn(image['id'], visible)
            self.assertNotIn(images[1 if owner == 1345 else 0]['id'], visible)
        self.assertTrue(memory.binding_complete())

    def test_identical_table_values_with_different_headers_remain_distinct(self):
        blocks = [{'id': str(i), 'text': '10', 'table_context': {'table_start': [header]}}
                  for i, header in enumerate(('Высота', 'Ширина'))]
        self.assertEqual(len(SourceMemory(blocks, [], 'model').blocks), 2)

    def test_only_extracted_facts_reach_later_tasks_and_all_originals_remain_addressable(self):
        inventory = [{'source_id': i, 'label': str(i)} for i in range(90)]
        blocks = [{'id': str(i), 'version': 'v', 'doc_id': 1, 'location': 'строка ' + str(i),
                   'text': 'EXCLUSIVE_RAW_' + str(i) + ' ' + ('Исходный текст ' * 300) + ' Требование: синий'} for i in range(90)]
        memory = SourceMemory(blocks, inventory, 'model')
        for page, key, batch in memory.pending():
            memory.save([{'id': block['id'], 'scope': 'item', 'source_ids': [int(block['location'].split()[-1])],
                'facts': [{'quote': 'Требование: синий'}]} for block in batch], batch, page, key)
        context = list(memory.context({0}))
        self.assertNotIn('EXCLUSIVE_RAW_', json.dumps(context))
        self.assertEqual(len(memory.blocks), 90)
        self.assertLess(size(context), size(blocks))
        self.assertTrue(memory.snapshot()['complete'])


@override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 1000000, 'max_output_tokens': 32000}})
class SourceRetrievalTests(TestCase):
    setUp = SourceMemoryPipelineTests.setUp
    engine = SourceMemoryPipelineTests.engine

    @override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True)
    def test_saved_notice_requirement_is_not_sent_for_another_ai_check(self):
        from tender_selection.national_regime import structured_item
        from tender_selection.services import _staged_document_analysis
        self.source.metadata = {'notification_national_regime': structured_item(
            {'restrictionsInfo': {'isProhibitionForeignPurchaseObjects': True}}, '$.position')}
        self.source.save(update_fields=['metadata'])
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'ТЗ'}]}}}
        self.tender.save(update_fields=['notification_raw'])
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(
            html='<p>Изделие поставляется в синем цвете. Применяется ПП 1875.</p>')
        engine = GatewayDocumentEnricher(max_cost_rub=10)
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})

        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            if 'blocks' in task:
                return {'items': [{'id': block['id'], 'scope': 'item', 'source_ids': [self.source.pk],
                    'purposes': ['structure', 'tz', 'national_regime'],
                    'facts': [{'quote': block['text']}]} for block in task['blocks']]}, {}
            if 'requested_source_ids' in task:
                block = next(iter(engine.source_memory.blocks.values()))
                return {'items': [{'source_id': self.source.pk, 'kind': 'finished', 'name': 'Изделие',
                    'reason': 'Один готовый товар', 'evidence': [{'fragment_id': block['id'], 'quote': block['text']}],
                    'goods': [{'name': 'Изделие', 'unit': 'шт', 'quantity_per_parent': 1}]}]}, {}
            self.assertNotIn('notification_evidence', task, 'Saved requirement was sent to AI again')
            return {'items': [{'key': good['key'], 'characteristics': []} for good in task.get('goods', [])]}, {}

        with patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=answer):
            _staged_document_analysis(job, engine)
        self.assertFalse(job.diagnostics.get('analysis_gaps'))
        self.assertEqual(job.diagnostics['stages']['national_regime']['cost_rub'], '0')

    @override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True)
    def test_addressed_document_pipeline_completes_without_repeating_original_documents(self):
        for count in (1, 90):
            for i in range(TenderSourceItem.objects.filter(tender=self.tender).count(), count):
                TenderSourceItem.objects.create(tender=self.tender, source_key=f"fixture:{i}", original_text=f"Изделие {i}", quantity=1, unit="шт")
            from tender_selection.services import _staged_document_analysis
            self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
                {'url': self.documents[0]['url'], 'fileName': 'ТЗ'}]}}}
            self.tender.save(update_fields=['notification_raw'])
            engine = GatewayDocumentEnricher(max_cost_rub=10)
            job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
            current_sources = list(TenderSourceItem.objects.filter(tender=self.tender))
            calls = []
            def answer(prompt, **kwargs):
                task = json.loads(prompt.rsplit('\n', 1)[1])
                calls.append((task, kwargs['shared_context']))
                if 'blocks' in task:
                    return {'items': [{'id': block['id'], 'scope': 'global', 'source_ids': [],
                        'purposes': ['structure', 'tz', 'national_regime'],
                        'facts': [{'quote': block['text']}]} for block in task['blocks']]}, {}
                if 'requested_source_ids' in task:
                    block = next(iter(engine.source_memory.blocks.values()))
                    self.assertIn('"fragment_id":"адрес из documents"', prompt)
                    self.assertNotIn('"doc_id":integer', prompt)
                    self.assertIn('Единая ссылка на документ', prompt)
                    # Reproduce the real job 222 response format: doc_id + quote
                    # without a fragment ID. The backend must resolve it itself.
                    return {'items': [{'source_id': pk, 'kind': 'finished', 'name': 'Изделие',
                        'reason': 'Один готовый товар', 'evidence': [{'doc_id': block['doc_id'], 'quote': block['text']}],
                        'goods': [{'name': 'Изделие', 'unit': 'шт', 'quantity_per_parent': 1}]} for pk in task['requested_source_ids']]}, {}
                return {'items': [{'key': good['key'], 'characteristics': []} for good in task.get('goods', [])]}, {}
            with override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True), patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=answer):
                _staged_document_analysis(job, engine)
            self.assertTrue(job.diagnostics['source_reading']['complete'])
            self.assertTrue(all(job.diagnostics['stages'][name]['state'] == 'complete' for name in ('structure', 'national_regime', 'tz')))
            self.assertFalse(job.diagnostics.get('analysis_gaps'))
            self.assertEqual(sum('blocks' in task for task, context in calls), 1 if count == 1 else 0)
            repeat = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
            with override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True), patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid repeat')):
                _staged_document_analysis(repeat, GatewayDocumentEnricher(max_cost_rub=10))
            self.assertEqual(repeat.diagnostics['document_analysis_reused'], job.pk)
            self.assertEqual(repeat.diagnostics['source_reading']['records'], job.diagnostics['source_reading']['records'])
            self.assertEqual(repeat.diagnostics.get('tender_conditions'), job.diagnostics.get('tender_conditions'))
            self.assertTrue(repeat.diagnostics['source_reading']['binding_complete'])

    @override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True)
    def test_contract_risk_is_published_before_structure_and_reused_without_model(self):
        from tender_selection.services import _staged_document_analysis
        from .services import TenderAIError
        self.tender.law, self.tender.source = 'fz44', Tender.EIS
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'Проект контракта'}]}}}
        self.tender.save(update_fields=['law', 'source', 'notification_raw'])
        clause = 'Срок исполнения договора — 5 календарных дней.'
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(html=f'<p>{clause}</p>')
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        engine = GatewayDocumentEnricher(max_cost_rub=10)
        saw_structure = []
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            if 'blocks' in task:
                return {'items': [{'id': block['id'], 'scope': 'global', 'source_ids': [],
                    'purposes': ['conditions', 'structure', 'tz'], 'facts': [{'quote': block['text']}],
                    'risk_values': {'execution_days': {'value': 5, 'quote': clause}}} for block in task['blocks']]}, {}
            if 'requested_source_ids' in task:
                saw_structure.append(True)
                self.tender.refresh_from_db()
                self.assertEqual(self.tender.risk_assessment['risk_facts']['execution_days'], 5)
                self.assertEqual(self.tender.risk_assessment['risk_level'], 'high')
                self.assertEqual(job.diagnostics['stages']['risk']['state'], 'complete')
                self.assertFalse(self.tender.risk_error)
                raise TenderAIError('Controlled structure failure after risk publication')
            return {'items': []}, {}
        with patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=answer):
            _staged_document_analysis(job, engine)
        self.assertTrue(saw_structure)
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.risk_assessment['risk_facts']['execution_days'], 5)
        self.assertEqual(job.diagnostics['stages']['risk']['state'], 'complete')
        from tender_selection.risk_assessment import refresh_risk_from_conditions
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Risk repeat must be offline')):
            refresh_risk_from_conditions(job, engine)
        self.assertTrue(job.diagnostics['stages']['risk']['reused'])
        self.assertEqual(job.diagnostics['stages']['risk']['cost_rub'], '0')

    @override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True)
    def test_read_facts_survive_unbound_product_and_product_edit_without_reread(self):
        from tender_selection.risk_assessment import refresh_risk_from_conditions
        from tender_selection.services import _risk_input_fingerprint
        from .document_evidence import risk_reading_context
        from .tender_data import mark_tender_inputs_changed
        from .models import TenderAnalysis
        self.tender.law, self.tender.source = 'fz44', Tender.EIS
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'Договор'}]}}}
        self.tender.save(update_fields=['law', 'source', 'notification_raw'])
        clause = 'Срок исполнения договора — 5 календарных дней.'
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(html=f'<p>{clause}</p><p>Материал изделия — картон.</p>')
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        engine = self.engine()
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            rows = []
            for block in task['blocks']:
                row = {'id': block['id'], 'source_ids': [], 'facts': [{'quote': block['text']}]}
                if '5 календарных дней' in block['text']:
                    row.update(scope='global', purposes=['conditions'], risk_values={'execution_days': {'value': 5, 'quote': '5 календарных дней'}})
                else:
                    row.update(scope='unassigned', purposes=['tz'], reason='Не установлена конкретная позиция')
                rows.append(row)
            return {'items': rows}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
        self.assertTrue(job.diagnostics['source_reading']['complete'])
        self.assertEqual(job.diagnostics['source_reading']['assignments'], [])
        context, complete = risk_reading_context(self.tender, job)
        self.assertTrue(complete)
        self.assertEqual(len(context['conditions']), 1)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('No repeated reading or risk call')):
            refresh_risk_from_conditions(job, engine)
        self.tender.refresh_from_db()
        self.assertEqual(job.diagnostics['stages']['risk']['state'], 'complete')
        self.assertEqual(self.tender.risk_assessment['risk_facts']['execution_days'], 5)
        self.assertTrue(self.tender.risk_assessment['risk_basis']['execution_days'][0]['source_ref']['fragment_id'])
        original = _risk_input_fingerprint(self.tender)
        self.source.original_text = 'Уточнённое изделие'
        self.source.save(update_fields=['original_text'])
        mark_tender_inputs_changed(self.tender)
        self.assertEqual(_risk_input_fingerprint(self.tender), original)
        self.assertFalse(self.tender.risk_assessment.get('stale'))
        self.assertTrue(TenderAnalysis.objects.filter(tender=self.tender, kind='risk', is_current=True).exists())
        repeated = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('No repeated reading or risk call')):
            resumed = self.engine()
            resumed.read_source_memory(repeated)
            refresh_risk_from_conditions(repeated, resumed)
        self.assertTrue(repeated.diagnostics['stages']['risk']['reused'])

    @override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True)
    def test_risk_repeat_reuses_verified_assessment_after_jsonb_reorders_saved_refs(self):
        from tender_selection.risk_assessment import refresh_risk_from_conditions, condition_excerpts, _card_summary
        from tender_selection.notification import parse_notification
        from tender_selection.services import _save_risk_result, _risk_input_fingerprint
        from .document_evidence import risk_reading_context
        from .source_memory import signature
        self.tender.law, self.tender.source = 'fz44', Tender.EIS
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'Проект контракта'}]}}}
        self.tender.save(update_fields=['law', 'source', 'notification_raw'])
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(
            html='<p>Срок исполнения договора — 5 календарных дней.</p><p>Поставка одной партией.</p>')
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        engine = self.engine()
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            rows = []
            for block in task['blocks']:
                values = ({'execution_days': {'value': 5, 'quote': '5 календарных дней'}}
                          if '5 календарных' in block['text'] else
                          {'delivery_mode': {'value': 'one_time', 'quote': 'Поставка одной партией'}})
                rows.append({'id': block['id'], 'scope': 'global', 'source_ids': [], 'purposes': ['conditions'],
                             'facts': [{'quote': block['text']}], 'risk_values': values})
            return {'items': rows}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Risk needs no model')):
            refresh_risk_from_conditions(job, engine)
        self.tender.refresh_from_db()
        self.assertTrue(self.tender.risk_assessment['risk_facts']['documents_sufficient'])
        # Reproduce a pre-fix stored completed job, with the old order-sensitive
        # key. Both old and new jobs reference exactly the same stored evidence.
        context, classified = risk_reading_context(self.tender, job)
        self.assertTrue(classified)
        excerpts = condition_excerpts(self.tender, job, context=context)
        old_key = signature(['shared-risk-v4-independent-facts', excerpts,
                             _card_summary(parse_notification(self.tender.notification_raw)), True, True])
        previous = dict(self.tender.risk_assessment, conditions_key=old_key)
        self.assertTrue(_save_risk_result(self.tender, previous, self.tender.risk_assessment_docs,
                                        expected_inputs=_risk_input_fingerprint(self.tender)))
        job.diagnostics['stages']['risk']['conditions_key'] = old_key
        job.save(update_fields=['diagnostics'])
        # Deliberately reverse the stored evidence on reuse. In PostgreSQL a
        # JSONB reload is also free to reorder the dictionary keys.
        job.refresh_from_db()
        reading = job.diagnostics['source_reading']
        self.assertGreaterEqual(len(reading['records']), 2)
        repeated = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'source_reading': {
            **reading, 'records': dict(reversed(list(reading['records'].items())))}})
        with patch('tender_selection.risk_assessment.condition_excerpts',
                   return_value=[{**row, 'id': str(index + 1)} for index, row in enumerate(reversed(excerpts))]), \
                patch('tenders.services._ai_gateway_json', side_effect=AssertionError('No paid repeat')):
            refresh_risk_from_conditions(repeated, GatewayDocumentEnricher())
        self.assertTrue(repeated.diagnostics['stages']['risk']['reused'])
        self.assertEqual(repeated.diagnostics['stages']['risk']['state'], 'complete')
        self.tender.refresh_from_db()
        self.assertFalse(self.tender.risk_error)
        self.assertEqual(self.tender.risk_assessment['risk_facts'], previous['risk_facts'])
        self.assertEqual(self.tender.risk_assessment['risk_basis'], previous['risk_basis'])
        # Same facts in either order have the same new key, without a second
        # history-dependent migration.
        third = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'source_reading': reading})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('No paid repeat')):
            refresh_risk_from_conditions(third, GatewayDocumentEnricher())
        self.assertTrue(third.diagnostics['stages']['risk']['reused'])
        self.assertEqual(third.diagnostics['stages']['risk']['conditions_key'],
                         repeated.diagnostics['stages']['risk']['conditions_key'])

    def test_item_fingerprint_survives_repartition_and_changes_with_its_source(self):
        engine = self.engine()
        memory = SourceMemory([{'id': 'a', 'doc_id': 1, 'version': 'v', 'location': '1', 'text': 'Цвет синий'}],
                              [{'source_id': self.source.pk}], engine.model)
        for page, key, batch in memory.pending():
            memory.save([{'id': block['id'], 'scope': 'item', 'source_ids': [self.source.pk],
                          'purposes': ['tz'], 'facts': [{'quote': 'Цвет синий'}]} for block in batch], batch, page, key)
        memory.source_map = {1: {'name': 'Source'}}
        engine.source_memory, engine.all_document_images = memory, []
        goods = [{'key': 'a', 'source_id': self.source.pk}, {'key': 'b', 'source_id': self.source.pk}]
        whole = engine.record_fingerprints('tz', 'Read', {'goods': goods})
        single = engine.record_fingerprints('tz', 'Read', {'goods': goods[:1]})
        self.assertEqual(whole['a'], single['a'])
        next(iter(memory.records.values()))['facts'][0]['quote'] = 'Цвет изменён'
        self.assertNotEqual(single['a'], engine.record_fingerprints('tz', 'Read', {'goods': goods[:1]})['a'])

    def test_model_can_read_addressed_original_without_repeating_other_documents(self):
        engine = self.engine()
        blocks = [{'id': str(i), 'doc_id': 1, 'version': 'v', 'location': str(i),
                   'text': 'ORIGINAL_' + str(i) + ' Цвет синий'} for i in range(2)]
        memory = SourceMemory(blocks, [{'source_id': self.source.pk}], engine.model)
        for page, key, batch in memory.pending():
            memory.save([{'id': block['id'], 'scope': 'item', 'source_ids': [self.source.pk],
                'facts': [{'quote': 'Цвет синий'}]} for block in batch], batch, page, key)
        engine.source_memory = memory
        engine.all_document_images = []
        memory.source_map = {1: {'name': 'Source'}}
        ids = list(memory.blocks)
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        calls = []
        def answer(prompt, **kwargs):
            context = kwargs['shared_context']
            calls.append(context)
            if len(calls) == 1:
                self.assertNotIn('ORIGINAL_', context)
                return {'read_manifest': {'doc_id': 1}}, {'prompt_tokens': 1000, 'completion_tokens': 10}
            if len(calls) == 2:
                self.assertNotIn('ORIGINAL_', context)
                self.assertEqual(json.loads(context)['source_manifest']['entries'][0]['id'], ids[0])
                return {'read_fragments': [ids[0]]}, {'prompt_tokens': 1000, 'completion_tokens': 10}
            self.assertIn('ORIGINAL_0', context)
            self.assertNotIn('ORIGINAL_1', context)
            return {'items': [{'key': 'good', 'characteristics': []}]}, {'prompt_tokens': 1000, 'completion_tokens': 10}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            rows, metrics = engine.ask_stage(job, 'tz', 'Read', {'goods': [{'key': 'good', 'source_id': self.source.pk}]}, output_tokens=2048)
        self.assertEqual(len(calls), 3)
        self.assertEqual(rows[0]['key'], 'good')
        self.assertTrue(metrics['dependencies'])

class ItemEvidenceBindingTests(SimpleTestCase):
    def memory(self):
        blocks = [{'id': str(i), 'version': 'v', 'doc_id': 1, 'location': 'ТЗ / Таблица 1', 'text': text}
                  for i, text in enumerate(['Кружка белая 350 мл', 'Футболка хлопок', 'Доставка одной партией'])]
        memory = SourceMemory(blocks, [{'source_id': 1}, {'source_id': 2}], 'model')
        for page, key, batch in memory.pending():
            memory.save([{'id': b['id'], 'scope': 'unassigned', 'source_ids': [], 'facts': [{'quote': b['text']}]} for b in batch], batch, page, key)
        return memory

    def test_positions_receive_only_their_evidence_and_delivery_stays_on_tender(self):
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        ids = list(memory.blocks)
        memory.assign([{'id': ids[0], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']},
                       {'id': ids[1], 'scope': 'item', 'source_ids': [2], 'purposes': ['tz']},
                       {'id': ids[2], 'scope': 'global', 'source_ids': [], 'purposes': ['delivery']}], list(memory.blocks.values()))
        self.assertEqual([b['facts'][0]['quote'] for b in memory.context({1}, 'tz')], ['Кружка белая 350 мл'])
        self.assertEqual([b['facts'][0]['quote'] for b in memory.context({2}, 'tz')], ['Футболка хлопок'])
        self.assertEqual([b['facts'][0]['quote'] for b in memory.context(set(), 'delivery')], ['Доставка одной партией'])

    def test_assignment_resume_preserves_reading_and_invalidates_changed_inventory_only(self):
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        block = next(iter(memory.blocks.values()))
        memory.assign([{'id': block['id'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']}], [block])
        restored = self.memory()
        restored.restore(memory.snapshot())
        restored.begin_assignment({'inventory': [1, 2]})
        self.assertEqual(len(restored.pending_assignments()), 2)
        restored.begin_assignment({'inventory': [1, 2, 3]})
        self.assertEqual(len(restored.pending_assignments()), 2)
        self.assertTrue(restored.snapshot()['complete'])

    def test_inventory_correction_reuses_exact_quotes_and_retained_links(self):
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        blocks = list(memory.blocks.values())
        memory.assign([{'id': blocks[0]['id'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']},
                       {'id': blocks[1]['id'], 'scope': 'item', 'source_ids': [2], 'purposes': ['tz']},
                       {'id': blocks[2]['id'], 'scope': 'unassigned', 'source_ids': [], 'purposes': ['delivery'], 'reason': 'Unclear'}], blocks)
        originals = [{**block, **block['occurrences'][0]} for block in blocks]
        corrected = SourceMemory(originals, [{'source_id': 1}, {'source_id': 3}], 'model')
        corrected.restore(memory.snapshot())
        self.assertFalse(list(corrected.pending()))
        corrected.begin_assignment({'inventory': [1, 3]})
        self.assertEqual(len(corrected.assignments), 1)
        self.assertEqual({block['id'] for block in corrected.pending_assignments()}, {blocks[1]['id'], blocks[2]['id']})

    def test_corrected_address_is_canonical_and_removed_target_never_revives_original(self):
        memory = self.memory()
        block = next(iter(memory.blocks.values()))
        key = memory.key(block['id'], memory.page_keys[0])
        memory.records[key].update(scope='item', source_ids=[1], purposes=['tz'])
        memory.begin_assignment({'inventory': [1, 2]})
        facts = memory.records[key]['facts']
        memory.assign([{'id': block['id'], 'scope': 'item', 'source_ids': [2], 'purposes': ['tz']}], [block])
        self.assertEqual(memory.records[key]['source_ids'], [2])
        self.assertEqual(memory.assignments[key]['source_ids'], [2])
        self.assertEqual(memory.records[key]['facts'], facts)
        self.assertEqual(list(memory.context({1}, 'tz')), [])
        self.assertTrue(list(memory.context({2}, 'tz')))
        originals = [{**row, **row['occurrences'][0]} for row in memory.blocks.values()]
        corrected = SourceMemory(originals, [{'source_id': 1}, {'source_id': 3}], 'model')
        corrected.restore(memory.snapshot())
        corrected.begin_assignment({'inventory': [1, 3]})
        current = corrected.records[corrected.key(block['id'], corrected.page_keys[0])]
        self.assertEqual(current['source_ids'], [])
        self.assertEqual(current['facts'], facts)
        self.assertEqual(list(corrected.context({1}, 'tz')), [])
        self.assertIn(block['id'], {row['id'] for row in corrected.pending_assignments()})

    def test_inventory_correction_does_not_reuse_changed_document(self):
        memory = self.memory()
        blocks = [{**block, 'version': 'changed'} for block in memory.blocks.values()]
        corrected = SourceMemory(blocks, [{'source_id': 1}], 'model')
        corrected.restore(memory.snapshot())
        self.assertEqual(len([block for _, _, batch in corrected.pending() for block in batch]), 3)

    def test_unresolved_binding_is_excluded_without_blocking_partial_context(self):
        memory = self.memory()
        self.assertEqual(list(memory.context({1})), [])
        memory.begin_assignment({'inventory': [1, 2]})
        self.assertEqual(list(memory.context({1}, 'tz')), [])
        self.assertTrue(memory.pending_assignments())

    def test_unassigned_does_not_block_or_attach_to_unrelated_goods(self):
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        blocks = list(memory.blocks.values())
        memory.assign([{'id': blocks[0]['id'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']},
                       {'id': blocks[1]['id'], 'scope': 'item', 'source_ids': [2], 'purposes': ['tz']},
                       {'id': blocks[2]['id'], 'scope': 'unassigned', 'source_ids': [], 'purposes': ['tz'], 'reason': 'Неясно'}], blocks)
        self.assertEqual([b['facts'][0]['quote'] for b in memory.context({1}, 'tz')], ['Кружка белая 350 мл'])
        self.assertEqual(memory.assignments[memory.key(blocks[2]['id'], memory.page_keys[0])]['scope'], 'unassigned')

    def test_reading_assignments_do_not_require_second_binding(self):
        memory = self.memory()
        blocks = list(memory.blocks.values())
        for block, scope, ids, purposes in ((blocks[0], 'item', [1], ['tz']), (blocks[1], 'item', [2], ['tz']), (blocks[2], 'global', [], ['delivery'])):
            key = memory.key(block['id'], memory.page_keys[0])
            memory.records[key].update(scope=scope, source_ids=ids, purposes=purposes)
        memory.begin_assignment({'inventory': [1, 2]})
        self.assertFalse(memory.pending_assignments())
        self.assertEqual(len(list(memory.context({1}, 'tz'))), 1)
        self.assertEqual(len(list(memory.context(set(), 'delivery'))), 1)

    def test_saved_binding_shapes_accept_singular_reference_and_unknown_purpose_separately(self):
        # Saved failed responses: source_id instead of source_ids, and unassigned / purposes=[].
        from .source_memory import resolve_assignment_rows
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        blocks = list(memory.blocks.values())
        aliases = {f'b{i}': block['id'] for i, block in enumerate(blocks)}
        response = [
            {'ids': ['b0'], 'scope': 'item', 'source_id': 1, 'purposes': ['tz'], 'reason': 'По строке спецификации'},
            {'id': 'b1', 'scope': 'unassigned', 'source_ids': [], 'purposes': [], 'reason': 'Назначение не определено'},
            {'ids': ['b2'], 'scope': 'global', 'source_ids': [], 'purposes': ['delivery']},
        ]
        memory.assign(resolve_assignment_rows(response, aliases), blocks)
        self.assertFalse(memory.pending_assignments())
        self.assertEqual([row['facts'][0]['quote'] for row in memory.context({1}, 'tz')], ['Кружка белая 350 мл'])
        self.assertEqual(list(memory.context({2}, 'tz')), [])
        restored = self.memory()
        restored.restore(memory.snapshot())
        restored.begin_assignment({'inventory': [1, 2]})
        self.assertFalse(restored.pending_assignments())
        self.assertEqual(restored.assignments, memory.assignments)
        self.assertEqual(response[0]['source_id'], 1)  # Original answer remains intact.

    def test_bad_fragment_preserves_good_links_and_original_facts(self):
        invalid_rows = [
            {'scope': 'item', 'source_ids': [999], 'purposes': ['tz']},
            {'scope': 'item', 'source_id': 1, 'source_ids': [2], 'purposes': ['tz']},
            {'scope': 'item', 'source_id': True, 'purposes': ['tz']},
            {'scope': 'global', 'source_ids': [1], 'purposes': ['tz']},
            {'scope': 'unassigned', 'source_ids': [1], 'purposes': [], 'reason': 'Неясно'},
            {'scope': 'unassigned', 'source_ids': [], 'purposes': [], 'reason': ''},
            {'scope': 'item', 'source_ids': [1], 'purposes': ['invented']},
            {'scope': 'item', 'source_ids': [1], 'purposes': []},
            {'scope': 'irrelevant', 'source_ids': [], 'purposes': ['tz'], 'reason': 'Прочее'},
        ]
        for invalid in invalid_rows:
            with self.subTest(row=invalid):
                memory = self.memory()
                memory.begin_assignment({'inventory': [1, 2]})
                blocks = list(memory.blocks.values())
                original = dict(memory.records)
                good = {'id': blocks[0]['id'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']}
                with self.assertRaises(ValueError):
                    memory.assign([good, {'id': blocks[1]['id'], **invalid}], blocks[:2])
                self.assertEqual(list(memory.assignments.values()), [good])
                # Good corrections replace the address, but never the extracted facts.
                self.assertEqual({key: row['facts'] for key, row in memory.records.items()},
                                 {key: row['facts'] for key, row in original.items()})
                good_key = memory.key(blocks[0]['id'], memory.page_keys[0])
                self.assertEqual(memory.records[good_key]['source_ids'], [1])
                self.assertEqual({key: row for key, row in memory.records.items() if key != good_key},
                                 {key: row for key, row in original.items() if key != good_key})

    def test_invalid_addresses_duplicates_and_missing_rows_do_not_discard_good_links(self):
        from .source_memory import resolve_assignment_rows
        for bad in (None, {'ids': []}, {'ids': 'b1'}, {'ids': ['unknown']},
                    {'id': 'b1', 'ids': ['b2']}, {'ids': ['b1', 'b1']}):
            with self.subTest(row=bad):
                memory = self.memory()
                memory.begin_assignment({'inventory': [1, 2]})
                blocks = list(memory.blocks.values())
                aliases = {f'b{i}': block['id'] for i, block in enumerate(blocks)}
                good = {'ids': ['b0'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']}
                invalid = {**bad, 'scope': 'item', 'source_ids': [2], 'purposes': ['tz']} if isinstance(bad, dict) else bad
                with self.assertRaises(ValueError):
                    memory.assign(resolve_assignment_rows([good, invalid], aliases), blocks)
                self.assertEqual(len(memory.assignments), 1)
                self.assertEqual(next(iter(memory.assignments.values()))['source_ids'], [1])

    def test_reading_without_purpose_does_not_invent_all_purposes(self):
        memory = self.memory()
        row = next(iter(memory.records.values()))
        row.update(scope='item', source_ids=[1])
        memory.begin_assignment({'inventory': [1, 2]})
        self.assertFalse(memory.assignments)
        self.assertEqual(len(memory.pending_assignments()), len(memory.blocks))

    def test_conflicting_duplicates_do_not_overwrite_confirmed_link(self):
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        block = next(iter(memory.blocks.values()))
        good = {'id': block['id'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']}
        memory.assign([good], [block])
        with self.assertRaisesMessage(ValueError, 'повторён'):
            memory.assign([good, {**good, 'source_ids': [2]}], [block])
        self.assertEqual(list(memory.assignments.values()), [good])

    def test_irrelevant_text_does_not_block_item_evidence(self):
        memory = self.memory()
        memory.begin_assignment({'inventory': [1, 2]})
        blocks = list(memory.blocks.values())
        memory.assign([{'id': blocks[0]['id'], 'scope': 'item', 'source_ids': [1], 'purposes': ['tz']},
                       {'id': blocks[1]['id'], 'scope': 'item', 'source_ids': [2], 'purposes': ['tz']},
                       {'id': blocks[2]['id'], 'scope': 'irrelevant', 'source_ids': [], 'purposes': [], 'reason': 'Не относится к товарам'}], blocks)
        self.assertEqual([b['facts'][0]['quote'] for b in memory.context({1}, 'tz')], ['Кружка белая 350 мл'])
        self.assertEqual(len(memory.snapshot()['assignments']), 3)

    def test_heading_hierarchy_is_retained_without_changing_existing_addresses(self):
        docs = {1: {'url': 'spec', 'source_html': '<h1>ТЗ</h1><h2>Спецификация</h2><p>Материал</p>', 'tables': []}}
        blocks = document_blocks(docs)
        self.assertEqual(blocks[-1]['structure']['headings'], ['ТЗ', 'Спецификация'])
        original = SourceMemory(blocks, [{'source_id': 1}], 'model')
        stripped = SourceMemory([{k: v for k, v in b.items() if k != 'structure'} for b in blocks], [{'source_id': 1}], 'model')
        self.assertEqual(list(original.blocks), list(stripped.blocks))

@override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 12000, 'max_output_tokens': 4096}})
class ItemBindingResumeTests(TestCase):
    setUp = SourceMemoryPipelineTests.setUp
    engine = SourceMemoryPipelineTests.engine

    def prepared(self, state=None):
        engine = self.engine()
        memory = SourceMemory(document_blocks(engine.document_lookup), [{'source_id': self.source.pk, 'label': self.source.original_text}], 'model')
        for page, key, batch in memory.pending():
            memory.save([{'id': b['id'], 'scope': 'unassigned', 'source_ids': [], 'facts': [{'quote': b['text']}]} for b in batch], batch, page, key)
        if state:
            memory.restore(state)
        engine.source_memory, engine.all_document_images = memory, []
        return engine

    def test_links_established_while_reading_survive_publish_and_skip_binding_calls(self):
        from .document_evidence import DocumentEvidence

        engine = self.prepared()
        memory = engine.source_memory
        for row in memory.records.values():
            row.update(scope='item', source_ids=[self.source.pk], purposes=['tz'])
        first = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        evidence = DocumentEvidence(first, memory, engine.document_lookup)
        first.diagnostics['source_reading'] = evidence.publish()
        first.save(update_fields=['diagnostics'])

        resumed = self.prepared()
        resumed.source_memory.records.clear()
        second = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Unexpected paid call')) as gateway:
            resumed.bind_source_memory(second)

        gateway.assert_not_called()
        self.assertFalse(resumed.source_memory.pending_assignments())
        self.assertEqual(second.diagnostics['stages']['source_binding']['state'], 'complete')
        self.assertEqual(
            list(resumed.source_memory.context({self.source.pk}, 'tz')),
            list(memory.context({self.source.pk}, 'tz')),
        )

    def test_inventory_fact_references_preserve_exact_values(self):
        engine = self.prepared()
        facts = [{'id': 0, 'name': 'Размер', 'value': '≥ 10 × 20 мм'},
                 {'id': 1, 'name': 'Размер', 'value': '≥ 10 × 20 мм'}]
        engine.working_context[self.source.pk]['baseline_facts'] = facts
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            expanded = [task['inventory_facts'][ref] for ref in task['inventory'][0]['baseline_facts']]
            self.assertEqual(expanded, [{k: v for k, v in fact.items() if k != 'id'} for fact in facts])
            self.assertEqual(len(task['inventory_facts']), 1)
            return {'items': [{'ids': [b['id'] for b in task['blocks']], 'scope': 'item',
                'source_ids': [self.source.pk], 'purposes': ['tz']}]}, {}
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.bind_source_memory(job)

    # This test verifies image transport, not rejection at the deliberately small
    # 12k context used for the other batching tests. The shared risk instructions
    # and conservative visual reservation must both fit.
    @override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 20000, 'max_output_tokens': 4096}})
    def test_visual_fragment_is_sent_again_when_binding_it_to_a_product(self):
        import base64
        import io
        from PIL import Image

        image = io.BytesIO()
        Image.new('RGB', (96, 134), 'white').save(image, format='JPEG')
        image_url = 'data:image/jpeg;base64,' + base64.b64encode(image.getvalue()).decode()
        engine = self.engine()
        document = engine.document_lookup[1]
        document['image_indexes'] = [1]
        document['image_contexts'] = [{'table': 1, 'row': 2,
                                       'nearby_cells': ['Блокнот', 'Синяя обложка']}]
        engine.document_images = engine.all_document_images = [image_url]
        memory = SourceMemory(document_blocks(engine.document_lookup, [image_url]),
                              [{'source_id': self.source.pk, 'label': self.source.original_text}], 'model')
        blocks = list(memory.blocks.values())
        rows = []
        for block in blocks:
            rows.append({'id': block['id'], 'scope': 'unassigned', 'source_ids': [],
                         'facts': [{'quote': 'Мелкая фотография товара'}] if block.get('image_index')
                                  else [{'quote': block['text']}]})
        memory.save(rows, blocks, memory.pages[0], memory.page_keys[0])
        engine.source_memory = memory

        visual_calls = []
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            visual = [block for block in task['blocks'] if block.get('image_index')]
            if visual:
                visual_calls.append(visual)
                self.assertEqual(visual[0]['structure']['nearby_cells'], ['Блокнот', 'Синяя обложка'])
                self.assertEqual(kwargs['image_data_urls'], [image_url])
                self.assertEqual(kwargs['image_labels'], [1])
            else:
                self.assertEqual(kwargs['image_data_urls'], [])
            return {'items': [{'ids': [block['id']], 'scope': 'item',
                               'source_ids': [self.source.pk], 'purposes': ['tz']}
                              for block in task['blocks']]}, {}

        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.bind_source_memory(job)
        self.assertEqual(len(visual_calls), 1)
        self.assertEqual(job.diagnostics['stages']['source_binding']['state'], 'complete')

    def test_saved_binding_formats_persist_unresolved_facts_without_paid_repeat(self):
        engine = self.prepared()
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        selected = None

        def answer(prompt, **kwargs):
            nonlocal selected
            task = json.loads(prompt.rsplit('\n', 1)[1])
            rows = []
            for block in task['blocks']:
                if selected is None:
                    selected = block['text']
                assigned = block['text'] == selected
                rows.append({'ids': [block['id']], 'scope': 'item' if assigned else 'unassigned',
                    'source_id': self.source.pk if assigned else None,
                    'purposes': ['tz'] if assigned else [], 'reason': 'По строке ТЗ' if assigned else 'Связь неясна'})
            return {'items': rows}, {}

        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.bind_source_memory(job)
        self.assertTrue(job.diagnostics['analysis_gaps'])
        original = list(engine.source_memory.context({self.source.pk}, 'tz'))
        self.assertEqual(len(original), 1)
        repeated = self.prepared()
        repeated.source_memory.records.clear()
        second = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid repeat')):
            repeated.bind_source_memory(second)
        self.assertEqual(list(repeated.source_memory.context({self.source.pk}, 'tz')), original)
        self.assertEqual(repeated.source_memory.snapshot()['read'], engine.source_memory.snapshot()['read'])
        self.assertEqual(second.diagnostics['analysis_gaps'], job.diagnostics['analysis_gaps'])

    def test_previously_rejected_singular_references_are_revalidated_without_model_call(self):
        first = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def saved_answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            return {'items': [{'ids': [block['id']], 'scope': 'item', 'source_id': self.source.pk,
                'purposes': ['tz']} for block in task['blocks']]}, {}
        with patch('tenders.services._ai_gateway_json', side_effect=saved_answer), patch.object(
                SourceMemory, 'assign', side_effect=ValueError('Прежняя проверка отклонила формат')):
            self.prepared().bind_source_memory(first)
        for name, stage in first.diagnostics['stages'].items():
            if name.startswith('binding:'):
                stage['validation_version'] = 'canonical-fact-sources-v10-resilient'
        first.save(update_fields=['diagnostics'])
        second = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid format retry')):
            engine = self.prepared()
            engine.bind_source_memory(second)
        self.assertFalse(engine.source_memory.pending_assignments())
        self.assertTrue(all(stage.get('reused_from') == first.pk for name, stage in
            second.diagnostics['stages'].items() if name.startswith('binding:')))

    @override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 16000, 'max_output_tokens': 4096}})
    def test_empty_binding_response_is_saved_without_blocking_other_packets(self):
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        sizes = []
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            sizes.append(len(task['blocks']))
            self.assertTrue(all(b['id'].startswith('b') for b in task['blocks']))
            if len(sizes) == 1:
                return {'items': []}, {'prompt_tokens': 100, 'completion_tokens': 9}
            return {'items': [{'ids': [b['id'] for b in task['blocks']], 'scope': 'item',
                'source_ids': [self.source.pk], 'purposes': ['tz']}]}, {'prompt_tokens': 100, 'completion_tokens': 30}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            self.prepared().bind_source_memory(job)
        stages = [row for name, row in job.diagnostics['stages'].items() if name.startswith('binding:')]
        self.assertTrue(any(row.get('result') == [] and row.get('state') == 'failed' for row in stages))
        self.assertEqual(job.diagnostics['stages']['source_binding']['state'], 'partial')
        repeated = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            self.prepared().bind_source_memory(repeated)
        self.assertEqual(repeated.diagnostics['stages']['source_binding']['state'], 'complete')

    def test_interrupted_binding_resumes_without_repaying_confirmed_associations(self):
        from .services import TenderAIError
        first = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        seen, calls = set(), []
        def answer(prompt, **kwargs):
            self.assertEqual(kwargs['thinking'], {'type': 'disabled'})
            self.assertIsNone(kwargs['reasoning_effort'])
            task = json.loads(prompt.rsplit('\n', 1)[1])
            calls.append(task)
            if len(calls) == 2:
                raise TenderAIError('Stopped')
            seen.update(b['text'] for b in task['blocks'])
            return {'items': [{'ids': [b['id'] for b in task['blocks']], 'scope': 'item',
                              'source_ids': [self.source.pk], 'purposes': ['tz']}]}, {'prompt_tokens': 100, 'completion_tokens': 20}
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            with self.assertRaises(TenderAIError):
                self.prepared().bind_source_memory(first)
        first.refresh_from_db()
        state = first.diagnostics['source_reading']
        self.assertTrue(state['complete'])
        self.assertGreater(len(state['assignments']), 0)
        second = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        def rest(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            self.assertFalse(seen.intersection(b['text'] for b in task['blocks']))
            self.assertEqual(task['inventory'][0]['quantity'], '1')
            seen.update(b['text'] for b in task['blocks'])
            return {'items': [{'ids': [b['id'] for b in task['blocks']], 'scope': 'item',
                              'source_ids': [self.source.pk], 'purposes': ['tz']}]}, {'prompt_tokens': 100, 'completion_tokens': 20}
        with patch('tenders.services._ai_gateway_json', side_effect=rest):
            engine = self.prepared(state)
            engine.bind_source_memory(second)
        self.assertEqual(len(seen), 30)
        self.source.refresh_from_db()
        self.assertEqual(len(self.source.metadata['evidence_links']['fragment_ids']), 30)
        self.assertEqual(self.source.metadata['evidence_links']['job_id'], second.pk)
        self.assertEqual(second.diagnostics['stages']['source_binding']['state'], 'complete')
        self.assertEqual(second.diagnostics['tender_conditions'], {'delivery': [], 'conditions': []})
        third = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'refresh': {}})
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid repeat')):
            self.prepared(second.diagnostics['source_reading']).bind_source_memory(third)


class WordOutlineTests(SimpleTestCase):
    def test_word_outline_survives_without_new_visible_markup(self):
        import io
        from docx import Document
        from tender_selection.documents import _docx_html
        doc = Document()
        doc.add_heading('Техническое задание', level=1)
        doc.add_heading('Спецификация', level=2)
        doc.add_paragraph('Материал: керамика')
        stream = io.BytesIO()
        doc.save(stream)
        html = _docx_html(stream.getvalue())
        self.assertNotIn('<h1', html)
        blocks = document_blocks({1: {'url': 'word', 'source_html': html, 'tables': []}})
        self.assertEqual(blocks[-1]['structure']['headings'], ['Техническое задание', 'Спецификация'])


@override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 12000, 'max_output_tokens': 4096}})
class SharedRequestSizingTests(SimpleTestCase):
    def test_plan_and_send_share_real_model_limits_without_monetary_cap(self):
        from .source_memory import RequestLimits, request_input_bound, plan_packets
        limits = RequestLimits('anthropic/claude-haiku-5-5', None, 32000)
        def bound(batch):
            return request_input_bound(''.join(batch), 'context')
        rows = ['x' * 2000] * 4
        batches = list(plan_packets(rows, lambda batch: limits.fits(bound(batch), 2048)))
        self.assertEqual(sum(map(len, batches)), 4)
        self.assertGreater(len(batches), 1)
        for batch in batches:
            size = bound(batch)
            actual = limits.available_output(size, 32000)
            self.assertGreaterEqual(actual, 2048)
            self.assertTrue(limits.fits(size, actual))
