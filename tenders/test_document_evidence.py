from unittest.mock import patch
from django.test import TestCase, override_settings

from tender_selection.models import DocumentPreview, TenderDocument
from .models import TenderComputeJob
from . import test_source_memory as fixtures


@override_settings(**fixtures.SourceMemoryPipelineTests._overridden_settings)
class DocumentEvidenceSmokeTests(TestCase):
    setUp = fixtures.SourceMemoryPipelineTests.setUp
    engine = fixtures.SourceMemoryPipelineTests.engine

    def read(self, job, scope='item', purposes=('tz',)):
        import json
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            return {'items': [{'ids': [block['id'] for block in task['blocks']],
                'scope': scope, 'source_ids': [self.source.pk] if scope == 'item' else [], 'purposes': list(purposes)}]}, {}
        engine = self.engine()
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
        return engine

    def test_reading_lives_with_document_and_survives_removal_of_job_diagnostics(self):
        job = TenderComputeJob.objects.create(tender=self.tender)
        engine = self.read(job)
        preview = DocumentPreview.objects.get(url=self.documents[0]['url'])
        self.assertTrue(preview.extraction['facts'])
        self.assertTrue(TenderDocument.objects.get(tender=self.tender).assignments)
        self.assertNotIn('fragments', job.diagnostics['source_reading'])
        self.assertNotIn('Требование 0:', str(job.diagnostics))
        expected = engine.source_memory.snapshot()['records']
        job.diagnostics = {}
        job.save(update_fields=['diagnostics'])
        repeat = TenderComputeJob.objects.create(tender=self.tender)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated paid reading')):
            repeated = self.engine()
            repeated.read_source_memory(repeat)
        self.assertEqual(repeated.source_memory.snapshot()['records'], expected)
        preview.refresh_from_db()
        self.assertEqual(len(preview.extraction['facts']), len(engine.source_memory.blocks))

    def test_new_content_does_not_reuse_old_reading(self):
        job = TenderComputeJob.objects.create(tender=self.tender)
        self.read(job)
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(html='<p>Новая редакция: размер 45 мм.</p>')
        repeat = TenderComputeJob.objects.create(tender=self.tender)
        with patch('tenders.services._ai_gateway_json', side_effect=RuntimeError('New content needs reading')):
            with self.assertRaisesRegex(RuntimeError, 'New content'):
                self.engine().read_source_memory(repeat)

    def test_general_conditions_are_references_and_remain_readable_without_job(self):
        from .document_evidence import condition_context
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'Условия поставки'}]}}}
        self.tender.save(update_fields=['notification_raw'])
        job = TenderComputeJob.objects.create(tender=self.tender)
        engine = self.read(job, scope='global', purposes=('delivery', 'conditions'))
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            engine.bind_source_memory(job)
        self.tender.refresh_from_db()
        self.assertTrue(self.tender.conditions['delivery'])
        self.assertNotIn('Требование 0:', str(self.tender.conditions))
        self.assertNotIn('Требование 0:', str(job.diagnostics))
        context = condition_context(self.tender)
        self.assertIn('Требование 0:', str(context))
        self.assertEqual(context, condition_context(self.tender, job))
        job.delete()
        self.assertEqual(context, condition_context(self.tender))
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        owner = get_user_model().objects.create_superuser('conditions-owner', password='test')
        self.client.force_login(owner)
        with patch('tender_selection.views.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.views.extras_for', return_value=([], [])):
            response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]))
        self.assertContains(response, 'Поставка и общие условия')
        self.assertContains(response, 'Требование 0:')
        # A temporary parsing failure must not erase already known conditions.
        from .calculation_v2_pipeline import GatewayDocumentEnricher
        unavailable = GatewayDocumentEnricher(max_cost_rub='10')
        with patch('tender_selection.services.documents_html'), patch.object(unavailable, '_bounded_documents',
                return_value=([], [{'url': self.documents[0]['url'], 'name': 'Условия поставки', 'reading_status': 'unreadable'}])):
            unavailable.prepare_stages(self.tender, [self.source], self.documents)
        partial = TenderComputeJob.objects.create(tender=self.tender)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Unavailable source')):
            unavailable.read_source_memory(partial)
            unavailable.bind_source_memory(partial)
        self.tender.refresh_from_db()
        self.assertEqual(condition_context(self.tender, partial), context)

    def test_reassignment_reuses_facts_and_keeps_previous_job_address(self):
        from .models import TenderSourceItem
        from .calculation_v2_pipeline import GatewayDocumentEnricher
        original = TenderComputeJob.objects.create(tender=self.tender)
        self.read(original)
        other = TenderSourceItem.objects.create(tender=self.tender, source_key='second', original_text='Другое изделие')
        engine = GatewayDocumentEnricher(max_cost_rub='10')
        with patch('tender_selection.services.documents_html'):
            engine.prepare_stages(self.tender, [self.source, other], self.documents)
        correction = TenderComputeJob.objects.create(tender=self.tender)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            engine.read_source_memory(correction)
        memory = engine.source_memory
        memory.begin_assignment('Проверенное исправление адресата')
        memory.assign([{'id': block['id'], 'scope': 'item', 'source_ids': [other.pk], 'purposes': ['tz']}
                       for block in memory.blocks.values()], list(memory.blocks.values()))
        correction.diagnostics['source_reading'] = engine.document_evidence.publish()
        correction.save(update_fields=['diagnostics'])
        from .document_evidence import DocumentEvidence
        from .source_memory import SourceMemory
        historical = SourceMemory(list(memory.blocks.values()), memory.inventory, 'model')
        historical_store = DocumentEvidence(original, historical, engine.document_lookup)
        historical_store.restore()
        self.assertTrue(all(row['source_ids'] == [self.source.pk] for row in historical.snapshot()['records'].values()))
        current = SourceMemory(list(memory.blocks.values()), memory.inventory, 'model')
        DocumentEvidence(TenderComputeJob.objects.create(tender=self.tender), current, engine.document_lookup).restore()
        # The current record and every consumer agree on the corrected product.
        self.assertEqual({tuple(row['source_ids']) for row in current.snapshot()['records'].values()}, {(other.pk,)})
        self.assertEqual(set(current.assignments), set(current.snapshot()['records']))
        self.assertEqual({tuple(row['source_ids']) for row in current.assignments.values()}, {(other.pk,)})
        self.assertEqual(list(current.context({self.source.pk}, 'tz')), [])
        self.assertTrue(list(current.context({other.pk}, 'tz')))
        self.assertEqual({key: row['facts'] for key, row in current.snapshot()['records'].items()},
                         {key: row['facts'] for key, row in historical.snapshot()['records'].items()})
        self.assertEqual({tuple(current.initial_reading(key)['source_ids']) for key in current.records}, {(self.source.pk,)})
        historical_store.publish()
        unchanged = SourceMemory(list(memory.blocks.values()), memory.inventory, 'model')
        DocumentEvidence(TenderComputeJob.objects.create(tender=self.tender), unchanged, engine.document_lookup).restore()
        self.assertEqual(unchanged.snapshot()['records'], current.snapshot()['records'])
        self.assertEqual(set(unchanged.assignments), set(current.assignments))
        self.assertEqual({tuple(row['source_ids']) for row in unchanged.assignments.values()}, {(other.pk,)})
        # Returning to a previous address changes the current choice, not the facts.
        before = len(TenderDocument.objects.get(tender=self.tender).assignments)
        DocumentEvidence(TenderComputeJob.objects.create(tender=self.tender), historical, engine.document_lookup).publish()
        restored = SourceMemory(list(memory.blocks.values()), memory.inventory, 'model')
        DocumentEvidence(TenderComputeJob.objects.create(tender=self.tender), restored, engine.document_lookup).restore()
        self.assertEqual(restored.snapshot()['records'], historical.snapshot()['records'])
        self.assertFalse(restored.assignments)
        self.assertEqual({tuple(row['source_ids']) for row in restored.snapshot()['records'].values()}, {(self.source.pk,)})
        self.assertEqual(len(TenderDocument.objects.get(tender=self.tender).assignments), before)

    def test_shared_file_does_not_share_tender_specific_addresses(self):
        from tender_selection.models import Tender
        from .models import TenderSourceItem
        from .calculation_v2_pipeline import GatewayDocumentEnricher
        self.read(TenderComputeJob.objects.create(tender=self.tender))
        other = Tender.objects.create(purchase_number='another-order')
        source = TenderSourceItem.objects.create(tender=other, source_key='item', original_text='Товар другого тендера')
        engine = GatewayDocumentEnricher(max_cost_rub='10')
        with patch('tender_selection.services.documents_html'):
            engine.prepare_stages(other, [source], self.documents)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            engine.read_source_memory(TenderComputeJob.objects.create(tender=other))
        self.assertTrue(engine.source_memory.snapshot()['complete'])
        self.assertTrue(all(row['scope'] == 'unassigned' and not row['source_ids']
                            for row in engine.source_memory.snapshot()['records'].values()))

    def test_new_document_version_retires_current_conditions_but_keeps_history(self):
        from .document_evidence import condition_context
        from tender_selection.services import store_document_preview
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'Условия поставки'}]}}}
        self.tender.save(update_fields=['notification_raw'])
        job = TenderComputeJob.objects.create(tender=self.tender)
        engine = self.read(job, scope='global', purposes=('delivery',))
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            engine.bind_source_memory(job)
        previous = condition_context(self.tender, job)
        with patch('tender_selection.services.extract_preview', return_value={'kind': 'docx', 'html': '<p>Новая редакция условий.</p>'}):
            store_document_preview(self.documents[0]['url'], 'Условия поставки', b'new-document', tender=self.tender)
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.conditions, {'delivery': [], 'conditions': []})
        self.assertEqual(condition_context(self.tender, job, current=False), previous)
        self.assertEqual(condition_context(self.tender, job), {'delivery': [], 'conditions': []})
        engine.document_evidence.save_conditions()
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.conditions, {'delivery': [], 'conditions': []})

    def test_old_complete_snapshot_is_adopted_without_paid_reading(self):
        original = TenderComputeJob.objects.create(tender=self.tender)
        engine = self.read(original)
        engine.source_memory.begin_assignment('Прежняя подтверждённая привязка')
        snapshot = engine.source_memory.snapshot()
        original.diagnostics = {'source_reading': snapshot}
        original.save(update_fields=['diagnostics'])
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(structure={}, extraction={})
        TenderDocument.objects.filter(tender=self.tender).update(assignments=[])
        job = TenderComputeJob.objects.create(tender=self.tender)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            self.assertTrue(self.engine().adopt_source_memory(job, snapshot))
        self.assertEqual(job.diagnostics['source_reading']['storage'], 'documents')
        self.assertNotIn('fragments', job.diagnostics['source_reading'])
        self.assertTrue(DocumentPreview.objects.get(url=self.documents[0]['url']).extraction['facts'])
        original.refresh_from_db()
        self.assertIn('fragments', original.diagnostics['source_reading'])

    def test_repeated_text_keeps_each_source_address_without_copying_facts(self):
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(
            html='<h2>Первая позиция</h2><p>Цвет синий.</p><h2>Вторая позиция</h2><p>Цвет синий.</p>')
        self.read(TenderComputeJob.objects.create(tender=self.tender))
        preview = DocumentPreview.objects.get(url=self.documents[0]['url'])
        facts = [fact for fact in preview.extraction['facts'].values() if fact['quote'] == 'Цвет синий.']
        self.assertEqual(len(facts), 2)
        fragments = [preview.structure['fragments'][fact['fragment_id']] for fact in facts]
        self.assertTrue(all(len(fragment['occurrences']) == 1 for fragment in fragments))
        self.assertEqual(len({fragment['location'] for fragment in fragments}), 2)

    @override_settings(CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 100000, 'max_output_tokens': 32000}})
    def test_same_visual_content_in_distinct_merged_product_rows_stays_separate(self):
        import base64
        import io
        import json
        from PIL import Image
        from .models import TenderSourceItem
        from .calculation_v2_pipeline import GatewayDocumentEnricher

        second = TenderSourceItem.objects.create(tender=self.tender, source_key='second',
                                                 original_text='Ежедневник', quantity=1, unit='шт')
        image = io.BytesIO()
        Image.new('RGB', (10, 10), 'white').save(image, format='PNG')
        uri = 'data:image/png;base64,' + base64.b64encode(image.getvalue()).decode()
        markup = '<table><tr><th>Товар</th><th>Характеристика</th><th>Фото</th></tr>'
        for name in (self.source.original_text, second.original_text):
            markup += f'<tr><td rowspan="2">{name}</td><td>Формат А5</td><td></td></tr>'
            markup += f'<tr><td>80 листов</td><td><img src="{uri}"></td></tr>'
        markup += '</table>'
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(html=markup)

        def engine_for_job():
            engine = GatewayDocumentEnricher(max_cost_rub='10')
            with patch('tender_selection.services.documents_html'):
                engine.prepare_stages(self.tender, [self.source, second], self.documents)
            return engine

        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            items = []
            for block in task['blocks']:
                row = {'id': block['id'], 'scope': 'global', 'source_ids': [], 'purposes': ['tz']}
                if block.get('image_index'):
                    self.assertTrue(block['structure']['containing_cell_id'])
                    self.assertIn(block['owner_source_id'], [self.source.pk, second.pk])
                    row['facts'] = [{'quote': 'Синяя обложка'}]
                items.append(row)
            return {'items': items}, {}

        job = TenderComputeJob.objects.create(tender=self.tender)
        engine = engine_for_job()
        with patch('tenders.services._ai_gateway_json', side_effect=answer):
            engine.read_source_memory(job)
            engine.bind_source_memory(job)
        self.assertTrue(job.diagnostics['source_reading']['binding_complete'])
        images = [block for block in engine.source_memory.blocks.values() if block.get('image_index')]
        self.assertEqual(len(images), 2)
        refs = []
        for owner, block in zip([self.source.pk, second.pk], images):
            proof = engine.stage_quote({'fragment_id': block['id'], 'quote': 'Синяя обложка'}, source_id=owner, purpose='tz')
            self.assertTrue(proof['document_ref']['cell_id'])
            refs.append(proof['document_ref'])
            other = second.pk if owner == self.source.pk else self.source.pk
            with self.assertRaisesRegex(ValueError, 'не относится к этому товару'):
                engine.stage_quote({'fragment_id': block['id'], 'quote': 'Синяя обложка'}, source_id=other, purpose='tz')
        self.assertNotEqual(refs[0]['fragment_id'], refs[1]['fragment_id'])
        self.assertNotEqual(refs[0]['cell_id'], refs[1]['cell_id'])
        text_refs = []
        for owner in (self.source.pk, second.pk):
            proof = engine.stage_quote({'quote': '80 листов'}, source_id=owner, purpose='tz')
            text_refs.append(proof['document_ref'])
        self.assertNotEqual(text_refs[0]['id'], text_refs[1]['id'])
        with self.assertRaisesRegex(ValueError, 'не относится к этому товару'):
            engine.stage_quote({'fragment_id': text_refs[0]['id'], 'quote': '80 листов'},
                               source_id=second.pk, purpose='tz')
        with self.assertRaisesRegex(ValueError, 'единственный подтверждённый'):
            engine.stage_quote({'quote': 'Текст отсутствует'}, source_id=self.source.pk, purpose='tz')
        repeat = TenderComputeJob.objects.create(tender=self.tender)
        restored = engine_for_job()
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid repeat')):
            restored.read_source_memory(repeat)
            restored.bind_source_memory(repeat)
        self.assertTrue(repeat.diagnostics['source_reading']['binding_complete'])
        self.assertEqual(job.diagnostics['source_reading']['records'], repeat.diagnostics['source_reading']['records'])

    def test_document_proposal_keeps_reference_to_shared_reading(self):
        from .calculation_v2_pipeline import assess_quality, enrich_suspicious_tender
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'ТЗ'}]}}}
        self.tender.save(update_fields=['notification_raw'])
        job = TenderComputeJob.objects.create(tender=self.tender)
        engine = self.read(job)
        identity, block = next(iter(engine.source_memory.blocks.items()))
        proof = engine.stage_quote({'fragment_id': identity, 'quote': block['text']})
        self.assertIn('document_ref', proof)
        goods = [{'key': 'good', 'source_id': self.source.pk, 'kind': 'finished', 'name': self.source.original_text,
            'unit': self.source.unit, 'quantity_per_parent': '1', 'parent_name': self.source.original_text,
            'reason': 'Один готовый товар', 'provenance': proof}]
        specs = engine.validate_specifications([{'key': 'good', 'characteristics': [{'name': 'Требование',
            'value': block['text'], 'resolution': 'new', 'baseline_refs': [], 'fragment_id': identity, 'quote': block['text']}]}], goods)
        engine.prepared_entries(goods, specs)
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            result = enrich_suspicious_tender(self.tender, assess_quality(self.tender, [self.source]), engine)
        proposal = result['created'][0]
        self.assertEqual(proposal.provenance['document_ref'], proof['document_ref'])
        link = TenderDocument.objects.get(pk=proof['document_ref']['document_id'])
        self.assertIn(proof['document_ref']['fragment_id'], link.preview.structure['fragments'])

    def test_new_shared_conditions_mark_saved_estimate_without_rewriting_it(self):
        from django.contrib.auth import get_user_model
        from tender_selection.services import push_to_estimate
        from .input_freshness import estimate_input_status
        from .models import TenderEstimate
        from copy import deepcopy
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': self.documents[0]['url'], 'fileName': 'Условия поставки'}]}}}
        self.tender.save(update_fields=['notification_raw'])
        DocumentPreview.objects.filter(url=self.documents[0]['url']).update(html='<p>Поставка осуществляется одной партией по адресу заказчика.</p>')
        owner = get_user_model().objects.create_superuser('conditions-estimate-owner', password='test')
        estimate = TenderEstimate.objects.get(pk=push_to_estimate(self.tender, owner))
        before = deepcopy(estimate.summary_snapshot)
        self.assertEqual(estimate_input_status(estimate)['state'], 'current')
        job = TenderComputeJob.objects.create(tender=self.tender)
        engine = self.read(job, scope='global', purposes=('delivery',))
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Repeated reading')):
            engine.bind_source_memory(job)
        self.assertEqual(estimate_input_status(estimate)['state'], 'stale')
        estimate.refresh_from_db()
        self.assertEqual(estimate.summary_snapshot, before)
