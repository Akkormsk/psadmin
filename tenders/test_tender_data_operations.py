"""New/active tender write flows; archive reads never trigger conversion."""
import json
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from docx import Document

from tender_selection.models import DocumentPreview, Tender, TenderDocument
from tender_selection.services import preview_tender_document, upload_tender_document_preview, push_to_estimate
from tender_selection.test_document_cache import CONTRACT_URL, _notification, _odt_container
from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality
from tenders.estimate_actions import persist_tender_estimate
from tenders.models import TenderAnalysis, TenderEstimate, TenderLine, TenderSettings
from tenders.tender_data import prepare_tender_for_write, publish_analysis


class TenderDataOperationsTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser('active-owner', password='test')
        self.tender = Tender.objects.create(purchase_number='new-print-order', notification_raw=_notification())

    def test_archive_read_does_not_activate_or_fetch_and_explicit_work_preserves_calculation(self):
        self.tender.data_version = Tender.DataVersion.LEGACY
        self.tender.status = Tender.DISMISSED
        self.tender.save(update_fields=['data_version', 'status'])
        estimate = TenderEstimate.objects.create(owner=self.owner, tender=self.tender, tender_number='local', name='Печать')
        line = TenderLine.objects.create(estimate=estimate, name='Буклет', quantity=100, nmck_unit=50, material_unit=20)
        def read_only(execute, sql, params, many, context):
            self.assertTrue(sql.lstrip().upper().startswith('SELECT'), sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(read_only), patch('tender_selection.services._fetch_doc_bytes', side_effect=AssertionError('Archive fetch')):
            result = preview_tender_document(self.owner, self.tender.pk, 1)
        self.assertTrue(result['error'])
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.data_version, Tender.DataVersion.LEGACY)
        with self.assertRaises(ValueError):
            prepare_tender_for_write(self.tender)
        self.tender.status = Tender.NEW
        self.tender.save(update_fields=['status'])
        prepare_tender_for_write(self.tender)
        line.refresh_from_db()
        self.assertEqual(self.tender.data_version, Tender.DataVersion.CURRENT)
        self.assertEqual((line.estimate_id, line.quantity, line.material_unit), (estimate.pk, 100, 20))

    def test_shared_save_keeps_ids_and_rejects_foreign_or_duplicate_rows(self):
        estimate = TenderEstimate.objects.create(owner=self.owner, tender=self.tender, tender_number='local', name='Печать')
        line = TenderLine.objects.create(estimate=estimate, name='Буклет', quantity=100, nmck_unit=50)
        settings = TenderSettings.objects.create()
        row = {'id': line.pk, 'name': line.name, 'quantity': '100', 'nmck_unit': '50', 'material_unit': '20'}
        data = {'tender_number': 'local', 'name': 'Печать', 'lines_json': json.dumps([row])}
        _, error, _ = persist_tender_estimate(self.owner, data, estimate, settings)
        self.assertIsNone(error)
        self.assertEqual(estimate.lines.get().pk, line.pk)
        for rows in ([], [{**row, 'id': line.pk + 1}], [row, row]):
            _, error, _ = persist_tender_estimate(self.owner, {**data, 'lines_json': json.dumps(rows)}, estimate, settings)
            self.assertIsNotNone(error)
            self.assertEqual(estimate.lines.get().pk, line.pk)

    def test_document_versions_keep_previous_content_and_reuse_identical_upload(self):
        with patch('tender_selection.services.extract_preview', return_value={'kind': 'docx', 'html': '<p>Бумага мелованная</p>'}) as parse:
            upload_tender_document_preview(self.owner, self.tender.pk, 1, b'original-document')
            upload_tender_document_preview(self.owner, self.tender.pk, 1, b'original-document')
        self.assertEqual(parse.call_count, 1)
        original = TenderDocument.objects.get(tender=self.tender, is_current=True)
        other = Tender.objects.create(purchase_number='other-print-order', notification_raw=_notification())
        with patch('tender_selection.services.extract_preview', side_effect=AssertionError('Repeated parse')):
            upload_tender_document_preview(self.owner, other.pk, 1, b'original-document')
        with patch('tender_selection.services.extract_preview', return_value={'kind': 'docx', 'html': '<p>Бумага офсетная</p>'}):
            upload_tender_document_preview(self.owner, self.tender.pk, 1, b'changed-document')
        original.refresh_from_db()
        self.assertFalse(original.is_current)
        self.assertEqual(original.preview.html, '<p>Бумага мелованная</p>')
        self.assertEqual(DocumentPreview.objects.filter(url=CONTRACT_URL).count(), 2)
        result = preview_tender_document(self.owner, self.tender.pk, 1)
        self.assertEqual(result['html'], '<p>Бумага офсетная</p>')
        self.assertEqual(preview_tender_document(self.owner, other.pk, 1)['html'], '<p>Бумага мелованная</p>')

    def test_analysis_reads_new_version_after_rereading_odt_with_unchanged_bytes(self):
        name = 'Приложение к ООЗ.odt'
        self.tender.notification_raw['source']['attachmentsInfo']['attachmentInfo'] = [
            {'url': CONTRACT_URL, 'fileName': name},
        ]
        self.tender.save(update_fields=['notification_raw'])

        data = _odt_container()
        old_preview = DocumentPreview.objects.create(
            url=CONTRACT_URL, filename=name, kind='zip-content',
            content_hash=sha256(data).hexdigest(), parser_version='document-preview-v1:.odt',
            html='<section data-document-archive-version="3"><h4>content.xml</h4></section>',
            error='content.xml: Формат не поддерживается для предпросмотра.',
        )
        old_link = TenderDocument.objects.create(tender=self.tender, source_key=CONTRACT_URL, preview=old_preview)

        converted = BytesIO()
        document = Document()
        document.add_paragraph('Поставка одной партией')
        document.add_table(rows=1, cols=1).cell(0, 0).text = 'Плотность бумаги 150 г/м²'
        document.save(converted)
        enricher = GatewayDocumentEnricher()
        attachments = assess_quality(self.tender, [])['documents']
        with patch('tender_selection.services._fetch_doc_bytes', return_value=data) as download, \
                patch('tender_selection.office.convert_office', return_value=converted.getvalue()) as convert:
            enricher.prepare_stages(self.tender, [], attachments)
            self.assertEqual(enricher.input_gaps, [])
            current = self.tender.document_versions.get(is_current=True)
            self.assertEqual(current.preview.kind, 'odt')
            self.assertEqual(enricher.stage_documents[0]['preview_id'], current.preview_id)
            self.assertIn('Поставка одной партией', enricher.stage_documents[0]['text'])
            self.assertIn('Плотность бумаги 150 г/м²', enricher.stage_documents[0]['evidence_text'])

            enricher.prepare_stages(self.tender, [], attachments)
            self.assertEqual(enricher.stage_documents[0]['preview_id'], current.preview_id)
            download.assert_called_once()
            convert.assert_called_once_with(data, name, 'docx')

        old_link.refresh_from_db()
        self.assertFalse(old_link.is_current)
        self.assertEqual(old_link.preview.kind, 'zip-content')

    def test_analysis_publication_is_idempotent_and_preserves_old_result(self):
        first = publish_analysis(self.tender, kind='risk', input_fingerprint='source-a', result={'level': 'unknown'})
        repeat = publish_analysis(self.tender, kind='risk', input_fingerprint='source-a', result={'level': 'unknown'})
        self.assertEqual(first.pk, repeat.pk)
        second = publish_analysis(self.tender, kind='risk', input_fingerprint='source-b', result={'level': 'attention'})
        first.refresh_from_db()
        self.assertFalse(first.is_current)
        self.assertEqual(first.result, {'level': 'unknown'})
        self.assertEqual(second.supersedes_id, first.pk)
        self.assertEqual(TenderAnalysis.objects.filter(is_current=True).count(), 1)

    def test_new_calculation_is_linked_at_creation_without_archive_transfer(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        self.tender.notification_raw = notification([raw_item('Буклет', '100')])
        self.tender.save(update_fields=['notification_raw'])
        estimate_id = push_to_estimate(self.tender, self.owner)
        line = TenderLine.objects.get(estimate_id=estimate_id)
        self.assertIsNotNone(line.commercial_item_id)
        self.assertEqual(line.commercial_item.tender_id, self.tender.pk)
        again = push_to_estimate(self.tender, self.owner)
        self.assertEqual(again, estimate_id)
        self.assertEqual(TenderLine.objects.get(estimate_id=again).pk, line.pk)
        _, error, _ = persist_tender_estimate(self.owner,
            {'tender_number': 'local', 'name': 'Печать', 'lines_json': json.dumps([
                {'id': line.pk, 'name': line.name, 'quantity': '100', 'nmck_unit': '50',
                 'material_unit': '20', 'requirements': {'source_item_id': line.requirements['source_item_id'] + 1}},
            ])}, TenderEstimate.objects.get(pk=estimate_id), TenderSettings.objects.get_or_create(pk=1)[0])
        self.assertIsNotNone(error)
        line.refresh_from_db()
        self.assertEqual(line.commercial_item.tender_id, self.tender.pk)

    def test_explicit_source_revision_keeps_working_subject_and_old_calculation(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items
        self.tender.notification_raw = notification([{**raw_item('Буклет', '100', '18.12'), 'sid': 'position-a'}])
        self.tender.save(update_fields=['notification_raw'])
        estimate_id = push_to_estimate(self.tender, self.owner)
        line = TenderLine.objects.get(estimate_id=estimate_id)
        original_item = line.commercial_item_id
        original_component = line.commercial_item.components.get().pk
        self.tender.notification_raw = notification([{**raw_item('Буклет', '200', '18.12'), 'sid': 'position-a'}])
        self.tender.save(update_fields=['notification_raw'])
        sources = ingest_source_items(self.tender)
        working = build_commercial_items(tender=self.tender, sources=sources)
        self.assertEqual(working[0].pk, original_item)
        self.assertEqual(working[0].components.get().pk, original_component)
        self.assertEqual(build_commercial_items(tender=self.tender, sources=sources)[0].pk, original_item)
        line.refresh_from_db()
        self.assertEqual(line.quantity, 100)
        self.assertEqual(line.commercial_item.quantity, 200)

    def test_return_to_previous_notice_revision_keeps_working_ids(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items
        from tenders.models import CalculationComponent, TenderCommercialItem

        def apply_revision(quantity):
            self.tender.notification_raw = notification([{**raw_item('Буклет', quantity, '18.12'), 'sid': 'position-a'}])
            self.tender.save(update_fields=['notification_raw'])
            sources = ingest_source_items(self.tender)
            self.assertEqual(len(sources), 1)
            working = build_commercial_items(tender=self.tender, sources=sources)
            self.assertEqual(len(working), 1)
            return sources[0], working[0]

        original_source, original = apply_revision('100')
        original_component_id = original.components.get().pk
        estimate_id = push_to_estimate(self.tender, self.owner)
        line = TenderLine.objects.get(estimate_id=estimate_id)
        self.assertEqual(line.commercial_item_id, original.pk)
        newer_source, newer = apply_revision('200')
        self.assertNotEqual(newer_source.pk, original_source.pk)
        self.assertEqual(newer_source.supersedes_id, original_source.pk)
        self.assertEqual(newer.pk, original.pk)
        self.assertEqual(newer.components.get().pk, original_component_id)

        for quantity, expected_source_id in [('100', original_source.pk),
                                              ('100', original_source.pk),
                                              ('200', newer_source.pk)]:
            source, item = apply_revision(quantity)
            self.assertEqual(source.pk, expected_source_id)
            self.assertEqual(item.pk, original.pk)
            self.assertEqual(item.quantity, int(quantity))
            self.assertEqual(item.components.get().pk, original_component_id)
            self.assertEqual(item.components.get().source_item_id, expected_source_id)
            self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 1)
            self.assertEqual(CalculationComponent.objects.filter(commercial_item=item).count(), 1)
            line.refresh_from_db()
            self.assertEqual(line.commercial_item_id, original.pk)
            self.assertEqual(line.quantity, 100)

    def test_first_materialized_newer_revision_can_return_to_older_revision(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items

        def ingest(quantity):
            self.tender.notification_raw = notification([{**raw_item('Буклет', quantity, '18.12'), 'sid': 'position-a'}])
            self.tender.save(update_fields=['notification_raw'])
            return ingest_source_items(self.tender)

        old_sources = ingest('100')
        new_sources = ingest('200')
        item = build_commercial_items(tender=self.tender, sources=new_sources)[0]
        component_id = item.components.get().pk
        reverted = ingest('100')
        self.assertEqual(reverted[0].pk, old_sources[0].pk)
        restored = build_commercial_items(tender=self.tender, sources=reverted)[0]
        self.assertEqual(restored.pk, item.pk)
        self.assertEqual(restored.components.get().pk, component_id)
        self.assertEqual(restored.components.get().source_item_id, old_sources[0].pk)
        self.assertEqual(self.tender.v2_commercial_items.count(), 1)

    def test_reordered_notice_rows_without_stable_identity_do_not_reassign_working_ids(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items
        from tenders.models import TenderCommercialItem, CalculationComponent

        rows = [raw_item('Буклет', '100', '18.12'), raw_item('Листовка', '200', '18.12')]
        self.tender.notification_raw = notification(rows)
        self.tender.save(update_fields=['notification_raw'])
        sources = ingest_source_items(self.tender)
        goods = build_commercial_items(tender=self.tender, sources=sources)
        snapshot = {good.pk: (good.display_name, good.quantity, good.components.get().pk,
                             good.components.get().source_item_id) for good in goods}
        evidence_ids = list(self.tender.v2_source_items.order_by('pk').values_list('pk', flat=True))
        self.tender.notification_raw = notification(list(reversed(rows)))
        self.tender.save(update_fields=['notification_raw'])

        with self.assertRaisesRegex(ValueError, 'Неоднозначное соответствие позиций извещения'):
            build_commercial_items(tender=self.tender, sources=ingest_source_items(self.tender))

        self.assertEqual(list(self.tender.v2_source_items.order_by('pk').values_list('pk', flat=True)), evidence_ids)
        self.assertEqual(set(self.tender.v2_source_items.filter(is_active=True).values_list('pk', flat=True)), set(evidence_ids))
        self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 2)
        self.assertEqual(CalculationComponent.objects.filter(commercial_item__tender=self.tender).count(), 2)
        for good in TenderCommercialItem.objects.filter(tender=self.tender):
            self.assertEqual((good.display_name, good.quantity, good.components.get().pk,
                              good.components.get().source_item_id), snapshot[good.pk])

    def test_new_identical_notice_row_does_not_replace_existing_working_item(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items

        row = {**raw_item('Буклет', '100', '18.12'), 'sid': 'position-a'}
        self.tender.notification_raw = notification([row])
        self.tender.save(update_fields=['notification_raw'])
        original = build_commercial_items(tender=self.tender, sources=ingest_source_items(self.tender))[0]
        component_id = original.components.get().pk
        self.tender.notification_raw = notification([row, {**row, 'sid': 'position-b'}])
        self.tender.save(update_fields=['notification_raw'])
        goods = build_commercial_items(tender=self.tender, sources=ingest_source_items(self.tender))
        self.assertEqual(len(goods), 2)
        self.assertEqual(goods[0].pk, original.pk)
        self.assertEqual(goods[0].components.get().pk, component_id)
        self.assertNotEqual(goods[1].pk, original.pk)

    def test_stable_eis_identity_survives_reordering_and_all_property_changes(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items
        from tenders.models import TenderCommercialItem, CalculationComponent
        from tender_selection.notification import parse_notification

        rows = [{**raw_item('Буклет', '100', '18.12'), 'sid': 'position-a'},
                {**raw_item('Листовка', '200', '18.12'), 'sid': 'position-b'}]

        def apply(rows):
            self.tender.notification_raw = notification(rows)
            self.tender.save(update_fields=['notification_raw'])
            sources = ingest_source_items(self.tender)
            goods = build_commercial_items(tender=self.tender, sources=sources)
            return {row['sid']: (good, source)
                    for row, source, good in zip(rows, sources, goods)}

        first = apply(rows)
        original = {sid: (good.pk, good.components.get().pk, good.source_key)
                    for sid, (good, source) in first.items()}
        revised_a = {**raw_item('Плакат', '350', '22.22'), 'sid': 'position-a',
                     'OKEI': {'nationalCode': '778'}}
        revised = [rows[1], revised_a]
        for current_rows in (revised, revised, rows):
            current = apply(current_rows)
            self.assertEqual({sid: (good.pk, good.components.get().pk, good.source_key)
                              for sid, (good, source) in current.items()}, original)
            self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 2)
            self.assertEqual(CalculationComponent.objects.filter(commercial_item__tender=self.tender).count(), 2)
            self.assertEqual([current[row['sid']][1].metadata['notification_index'] for row in current_rows], [0, 1])
            self.assertEqual([row['external_position_id'] for row in parse_notification(self.tender.notification_raw)['items']],
                             [row['sid'] for row in current_rows])

    def test_duplicate_eis_sid_is_rejected_without_mutation(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items

        row = {**raw_item('Буклет', '100'), 'sid': 'position-a'}
        self.tender.notification_raw = notification([row])
        self.tender.save(update_fields=['notification_raw'])
        source = ingest_source_items(self.tender)[0]
        good = build_commercial_items(tender=self.tender, sources=[source])[0]
        self.tender.notification_raw = notification([row, {**row, 'name': 'Листовка'}])
        self.tender.save(update_fields=['notification_raw'])
        with self.assertRaisesRegex(ValueError, 'Повторяющийся идентификатор'):
            ingest_source_items(self.tender)
        self.assertEqual(self.tender.v2_source_items.get().pk, source.pk)
        self.assertEqual(self.tender.v2_commercial_items.get().pk, good.pk)

    def test_changed_legacy_notice_without_identity_does_not_replace_working_item(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items

        self.tender.notification_raw = notification([raw_item('Буклет', '100', '18.12')])
        self.tender.save(update_fields=['notification_raw'])
        source = ingest_source_items(self.tender)[0]
        good = build_commercial_items(tender=self.tender, sources=[source])[0]
        component_id = good.components.get().pk
        self.tender.notification_raw = notification([raw_item('Плакат', '350', '22.22')])
        self.tender.save(update_fields=['notification_raw'])
        with self.assertRaisesRegex(ValueError, 'Неоднозначное соответствие'):
            ingest_source_items(self.tender)
        good.refresh_from_db()
        self.assertEqual((good.display_name, good.quantity, good.components.get().pk), ('Буклет', 100, component_id))
        self.assertEqual(self.tender.v2_source_items.get().pk, source.pk)
        self.assertEqual(self.tender.v2_commercial_items.get().pk, good.pk)

    def test_identical_legacy_addition_requires_resolution(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items
        row = raw_item('Буклет', '100', '18.12')
        self.tender.notification_raw = notification([row])
        self.tender.save(update_fields=['notification_raw'])
        source = ingest_source_items(self.tender)[0]
        good = build_commercial_items(tender=self.tender, sources=[source])[0]
        self.tender.notification_raw = notification([row, row])
        self.tender.save(update_fields=['notification_raw'])
        with self.assertRaisesRegex(ValueError, 'Неоднозначное соответствие'):
            ingest_source_items(self.tender)
        self.assertEqual(self.tender.v2_source_items.get().pk, source.pk)
        self.assertEqual(self.tender.v2_commercial_items.get().pk, good.pk)

    def test_old_notice_without_normalized_annotation_keeps_accepted_working_ids(self):
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from tenders.calculation_v2_pipeline import ingest_source_items, build_commercial_items
        from tenders.tender_data import notification_source_fingerprint
        from tenders.models import TenderCommercialItem, CalculationComponent
        row = raw_item('Буклет', '100', '18.12', [
            {'name': 'Материал', 'values': {'value': {'qualityDescription': 'Бумага'}}}])
        self.tender.notification_raw = notification([row])
        self.tender.save(update_fields=['notification_raw'])
        source = ingest_source_items(self.tender)[0]
        # Reproduce the historical representation without the new
        # derived normalization field, not a different procurement.
        facts = source.requirements['characteristics']
        self.assertTrue(facts)
        self.assertTrue(all('normalized_value' in fact for fact in facts))
        source.requirements = {**source.requirements, 'characteristics': [
            {key: value for key, value in fact.items() if key != 'normalized_value'} for fact in facts]}
        source.save(update_fields=['requirements'])
        good = build_commercial_items(tender=self.tender, sources=[source])[0]
        original = (source.pk, good.pk, good.components.get().pk)
        # The current parser also exposes the previously unavailable SID.
        self.tender.notification_raw = notification([{**row, 'sid': 'stable-eis-position'}])
        self.tender.save(update_fields=['notification_raw'])
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Identity must not use AI')):
            current = ingest_source_items(self.tender)[0]
            goods = build_commercial_items(tender=self.tender, sources=[current])
        self.assertEqual((current.pk, goods[0].pk, goods[0].components.get().pk), original)
        self.assertEqual(self.tender.v2_source_items.count(), 1)
        self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 1)
        self.assertEqual(CalculationComponent.objects.filter(commercial_item__tender=self.tender).count(), 1)
        self.assertEqual(notification_source_fingerprint(source), notification_source_fingerprint(current))
