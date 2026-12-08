from unittest.mock import Mock, patch
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from tenders import test_source_routes as route_fixtures
from tenders.models import TenderComputeJob
from .services import _run_document_analysis, refresh_document_analysis, source_route_for


class IntakeRefreshTests(TestCase):
    def test_admin_cost_includes_failed_answers_and_is_hidden_from_manager(self):
        from tenders.analysis_presentation import resolve_tender_analysis_status
        from .services import tender_refresh_status_for
        job = self.create_job()
        job.status = 'partial'
        job.diagnostics['enrichment'] = [{
            'model': 'anthropic/claude-haiku-5-5',
            'provider_call_happened': True,
            'usage': {'prompt_tokens': 119578, 'completion_tokens': 32000},
            'incomplete_response': {'content': 'private partial output'},
        }]
        job.save()
        data = tender_refresh_status_for(self.user, self.tender.pk)
        self.assertEqual(data['cost']['amount_rub'], '3.774303')
        self.assertIn('3,77', data['cost']['label'])
        self.assertNotIn('private partial', str(data))
        from tenders.business_registry import execute_tool
        self.assertEqual(execute_tool('tender.refresh_status', self.user, {'tender_id': self.tender.pk})['cost'], data['cost'])
        state = self.client.get(reverse('tender_selection:analysis_status'), {'ids': self.tender.pk}).json()['statuses'][0]
        self.assertEqual(state['cost'], data['cost'])
        self.assertNotIn('private partial', str(state))
        job.diagnostics['routing'] = {'model': 'unknown/model', 'usage': {'completion_tokens': 1}}
        job.save()
        self.assertTrue(resolve_tender_analysis_status(self.tender).cost['incomplete'])
        manager = get_user_model().objects.create_user('cost-manager')
        with patch('tender_selection.services.tender_viewable_by', return_value=True):
            self.assertNotIn('cost', tender_refresh_status_for(manager, self.tender.pk))

    def setUp(self):
        # This fixture invokes the worker synchronously inside Django TestCase's
        # transaction; the actual background worker owns its own connection.
        if isinstance(self, TestCase):
            connection_cleanup = patch('django.db.close_old_connections')
            connection_cleanup.start()
            self.addCleanup(connection_cleanup.stop)
        route_fixtures.SourceRouteTests.setUp(self)
        self.user = get_user_model().objects.create_superuser('intake-owner', password='test')
        self.client.force_login(self.user)

    def create_job(self):
        with patch('threading.Thread'), self.captureOnCommitCallbacks(execute=True):
            result = refresh_document_analysis(self.user, self.tender.pk)
        return TenderComputeJob.objects.get(pk=result['job_id'])

    def run_job(self, job):
        # This synchronous invocation runs inside TestCase's outer transaction.
        # The production worker owns its connection; keep the test connection open.
        with patch('django.db.close_old_connections'), patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw) as notification, patch('tender_selection.services.extras_for'), patch('tenders.calculation_v2_pipeline.enrich_suspicious_tender', return_value={'created': [], 'state': 'no_change', 'diagnostics': []}) as enrich:
            _run_document_analysis(job.pk, enricher=Mock(cost_rub=0, diagnostics={}), router=self.router)
        job.refresh_from_db()
        return notification, enrich

    def test_notice_risk_is_persisted_before_document_processing(self):
        from .models import Tender
        self.tender.law, self.tender.source = 'fz44', Tender.EIS
        self.tender.save(update_fields=['law', 'source'])
        job = self.create_job()
        def incomplete(job, engine):
            job.tender.refresh_from_db()
            self.assertTrue(job.tender.risk_assessment['preliminary'])
            self.assertIsNotNone(job.tender.risk_checked_at)
            self.assertIsNone(engine.max_cost_rub)
            raise ValueError('Документы пока недоступны')
        with patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services._refresh_intake_profile', return_value='fit'), patch('tender_selection.services._staged_document_analysis', side_effect=incomplete):
            _run_document_analysis(job.pk, router=self.router)
        self.tender.refresh_from_db()
        self.assertTrue(self.tender.risk_assessment['preliminary'])
        self.assertIn('risk_factors', self.tender.risk_assessment)
        job.refresh_from_db()
        self.assertEqual(job.diagnostics['stages']['risk_preliminary']['cost_rub'], '0')

    def test_incomplete_source_binding_still_builds_preliminary_routes(self):
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
        job = self.create_job()
        def incomplete(job, engine):
            job.diagnostics['analysis_gaps'] = [{'stage': 'source_binding', 'reason': 'Не завершена привязка'}]
            return {'created': [], 'state': 'binding_incomplete', 'diagnostics': []}
        with patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services._refresh_intake_profile', return_value='fit'), patch('tender_selection.services._staged_document_analysis', side_effect=incomplete):
            _run_document_analysis(job.pk, enricher=GatewayDocumentEnricher(max_cost_rub=10), router=self.router)
        job.refresh_from_db()
        self.router.route.assert_called_once()
        self.assertEqual(job.status, 'needs_review')
        self.assertIsNotNone(job.completed_at)
        self.assertEqual(job.diagnostics['refresh']['stage'], 'complete')
        from tenders.models import ComponentRoutePlan
        self.assertTrue(ComponentRoutePlan.objects.get().metadata['preliminary'])

    def test_routes_only_refresh_keeps_incomplete_document_binding_visible(self):
        from django.utils import timezone
        from tenders.analysis_presentation import specification_status
        from .services import _document_input_fingerprint

        previous = TenderComputeJob.objects.create(
            tender=self.tender,
            version='v2-intake-refresh',
            status='needs_review',
            completed_at=timezone.now(),
            diagnostics={
                'document_input_fingerprint': _document_input_fingerprint(self.tender),
                'stages': {
                    'documents': {'state': 'complete', 'result': {'documents': []}},
                    'source_reading': {'state': 'complete'},
                    'source_binding': {'state': 'partial', 'outcome': 'source_only'},
                    'structure': {'state': 'complete', 'result': []},
                    'national_regime': {'state': 'complete', 'result': []},
                    'tz': {'state': 'complete', 'result': []},
                },
                'analysis_gaps': [{'stage': 'source_binding', 'reason': 'Не все сведения привязаны к товарам.'}],
            },
        )
        with patch('threading.Thread'):
            result = refresh_document_analysis(self.user, self.tender.pk, routes_only=True)
        repeated = TenderComputeJob.objects.get(pk=result['job_id'])

        self.assertEqual(repeated.diagnostics['stages']['source_binding']['reused_from'], previous.pk)
        self.assertEqual(repeated.diagnostics['analysis_gaps'], previous.diagnostics['analysis_gaps'])
        self.assertEqual(specification_status(self.tender, job=repeated)['state'], 'partial')

    def test_budget_exhausted_during_documents_does_not_run_routes_or_profile_again(self):
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
        job = self.create_job()
        def incomplete(job, engine):
            job.diagnostics['awaiting_budget'] = True
            return {'created': [object()], 'state': 'needs_review', 'diagnostics': []}
        with patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services._refresh_intake_profile', return_value='fit') as profile, patch('tender_selection.services._staged_document_analysis', side_effect=incomplete):
            _run_document_analysis(job.pk, enricher=GatewayDocumentEnricher(max_cost_rub=10), router=self.router)
        job.refresh_from_db()
        self.router.route.assert_called_once()
        self.assertEqual(profile.call_count, 1)
        self.assertEqual(job.status, 'partial')

    def test_item_collection_only_skips_profile_and_routing(self):
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
        job = self.create_job()
        def collected(job, engine):
            job.diagnostics.setdefault('stages', {})['tz'] = {'state': 'complete'}
            return {'created': [], 'state': 'no_change', 'diagnostics': []}
        with patch.dict('os.environ', {'PSADMIN_ITEM_COLLECTION_ONLY': '1'}), patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services._refresh_intake_profile') as profile, patch('tender_selection.services._staged_document_analysis', side_effect=collected):
            _run_document_analysis(job.pk, enricher=GatewayDocumentEnricher(max_cost_rub=10), router=self.router)
        job.refresh_from_db()
        profile.assert_not_called()
        self.router.route.assert_not_called()
        self.assertTrue(job.diagnostics['items_only'])
        self.assertEqual(job.diagnostics['stages']['routing']['state'], 'deferred')

    def test_one_refresh_loads_notification_then_routes_without_estimate_or_provider_calculators(self):
        job = self.create_job()
        with patch('tenders.provider_execution.calculate_routed_provider_lines') as calculate:
            notification, enrich = self.run_job(job)
        self.assertEqual(job.status, 'ready')
        notification.assert_called_once_with(job.tender, force=True)
        self.assertEqual(enrich.call_count, 1)
        calculate.assert_not_called()
        self.assertFalse(self.tender.estimates.exists())
        self.assertIsNotNone(job.started_at)
        self.assertIsNotNone(job.completed_at)
        self.assertEqual(source_route_for(self.user, self.tender.pk, self.source.pk)['state'], 'ready')

    def test_second_refresh_reuses_document_analysis_and_saved_route(self):
        self.run_job(self.create_job())
        notification, enrich = self.run_job(self.create_job())
        notification.assert_called_once()
        enrich.assert_not_called()
        self.assertEqual(self.router.route.call_count, 1)

    def test_update_tender_preserves_working_ids_across_notice_revisions(self):
        from tenders.models import TenderCommercialItem, CalculationComponent, ComponentRoutePlan
        from tenders.calculation_v2_pipeline import ingest_source_items
        from tenders.test_calculation_v2_pipeline import notification, raw_item

        # Begin with identified notice positions before any working goods exist.
        self.source.delete()
        rows = [{**raw_item("Изделие", "12", "code"), "sid": "position-a"},
                {**raw_item("Другое изделие", "24", "code"), "sid": "position-b"}]
        self.tender.notification_raw = notification(rows)
        self.tender.save(update_fields=["notification_raw"])
        ingest_source_items(self.tender)

        def snapshot():
            return {item.source_item.metadata["external_position_id"]:
                    (item.commercial_item_id, item.pk, item.route_plans.get().pk,
                     tuple(item.route_plans.get().steps.values_list("pk", flat=True)))
                    for item in CalculationComponent.objects.filter(
                        commercial_item__tender=self.tender, status="active").select_related("source_item")}

        self.run_job(self.create_job())
        initial = snapshot()
        self.assertEqual(len(initial), 2)
        self.run_job(self.create_job())
        self.assertEqual(snapshot(), initial)
        self.assertEqual(self.router.route.call_count, 1)

        revised = {**rows[0], "name": "Уточнённое изделие", "quantity": {"value": "48"}}
        self.tender.notification_raw = notification([rows[1], revised])
        self.tender.save(update_fields=["notification_raw"])
        self.run_job(self.create_job())
        self.assertEqual(snapshot(), initial)
        self.assertEqual(self.router.route.call_count, 2)
        self.assertEqual([item.pk for item in self.router.route.call_args.kwargs["items"]], [initial["position-a"][1]])
        self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 2)
        self.assertEqual(ComponentRoutePlan.objects.filter(commercial_item__tender=self.tender).count(), 2)

    def test_failed_latest_job_does_not_hide_successful_cached_document_analysis(self):
        first = self.create_job()
        self.run_job(first)
        TenderComputeJob.objects.create(tender=self.tender, version='v2-intake-refresh', status='partial',
            diagnostics={'document_input_fingerprint': first.diagnostics['document_input_fingerprint'],
                         'enrichment_state': 'system_extraction_failure'})
        _, enrich = self.run_job(self.create_job())
        enrich.assert_not_called()
        self.assertEqual(self.router.route.call_count, 1)

    def test_operator_acceptance_uses_normal_update_and_a_cache_only_repeat(self):
        import io
        import json
        from decimal import Decimal
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from django.test import override_settings
        from .models import DocumentPreview, Tender
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
        url = 'https://zakupki.gov.ru/synthetic-command-contract'
        clause = 'Изделие. Срок исполнения договора — 5 календарных дней.'
        self.tender.law, self.tender.source = 'fz44', Tender.EIS
        self.tender.notification_raw['source']['attachmentsInfo']['attachmentInfo'] = [{'url': url, 'fileName': 'Договор'}]
        self.tender.notification_raw['source']['purchaseResponsibleInfo'] = {'responsibleOrgInfo': {'fullName': 'Заказчик'}}
        self.tender.save(update_fields=['law', 'source', 'notification_raw'])
        DocumentPreview.objects.create(url=url, kind='docx', html=f'<p>{clause}</p>')
        engines = []
        def run_selected(user, tender_id):
            self.assertEqual(tender_id, self.tender.pk)
            job = self.create_job()
            engine = GatewayDocumentEnricher(max_cost_rub=10)
            engines.append(engine)
            _run_document_analysis(job.pk, enricher=engine, router=self.router)
            return {'job_id': job.pk, 'started': True}
        def answer(prompt, **kwargs):
            task = json.loads(prompt.rsplit('\n', 1)[1])
            if 'blocks' in task:
                return {'items': [{'id': block['id'], 'scope': 'global', 'source_ids': [],
                    'purposes': ['conditions', 'structure', 'tz'],
                    'facts': [{'quote': block['text']}],
                    'risk_values': {'execution_days': {'value': 5, 'quote': '5 календарных дней'}}}
                    for block in task['blocks']]}, {}
            if 'requested_source_ids' in task:
                block = next(iter(engines[-1].source_memory.blocks.values()))
                return {'items': [{'source_id': pk, 'kind': 'finished', 'name': 'Изделие',
                    'reason': 'Один готовый товар', 'evidence': [{'fragment_id': block['id'], 'quote': block['text']}],
                    'goods': [{'name': 'Изделие', 'unit': 'шт', 'quantity_per_parent': 1}]}
                    for pk in task['requested_source_ids']]}, {}
            return {'items': [{'key': good['key'], 'characteristics': []} for good in task.get('goods', [])]}, {}
        output = io.StringIO()
        with override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True, CALCULATION_V2_PREPARATION_ENABLED=False,
            CALCULATION_V2_CONTEXT_LIMITS={'anthropic/claude-haiku-5-5': {'max_input_tokens': 1000000, 'max_output_tokens': 32000}}), patch('tender_selection.services.refresh_document_analysis', side_effect=run_selected) as refresh, patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.documents_html'), patch('tender_selection.services.extras_for'), patch('tender_selection.services._refresh_intake_profile', return_value='review'), patch('tenders.services._ai_gateway_json', side_effect=answer):
            try:
                call_command('prepare_tender_documents', tender_number=self.tender.purchase_number,
                    max_cost_rub=Decimal('14'), apply=True, full_refresh=True, stdout=output)
            except CommandError as exc:
                self.fail(f'{exc}: {output.getvalue()}')
        reports = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual([report['cache_repeat'] for report in reports], [False, True])
        self.assertTrue(reports[1]['document_reused'])
        self.assertEqual(reports[1]['routes'][str(self.source.pk)]['state'], 'ready')
        self.assertEqual(self.router.route.call_count, 1)
        self.assertTrue(all(report['steps']['risk']['state'] == 'complete' for report in reports))
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.risk_assessment['risk_facts']['execution_days'], 5)
        self.assertFalse(self.tender.risk_error)

    def test_routing_job_blocks_duplicate_click_and_progress_is_read_only(self):
        job = self.create_job(); job.status = 'routing'; job.diagnostics['refresh'] = {'stage': 'routing', 'label': 'Строим маршруты…'}; job.save()
        with patch('threading.Thread') as thread, self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(refresh_document_analysis(self.user, self.tender.pk)['started'])
        thread.assert_not_called()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse('tender_selection:analysis_status'), {'ids': self.tender.pk, 'details': self.tender.pk})
        state = response.json()['statuses'][0]
        self.assertEqual(state['label'], 'Строим маршруты…')
        self.assertEqual(state['progress']['stage'], 'routing')
        self.assertIn('elapsed_seconds', state['progress'])
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))

    def test_saved_route_read_uses_same_service_and_never_runs_model(self):
        self.run_job(self.create_job())
        url = reverse('tender_selection:item_route', args=[self.tender.pk, self.source.pk])
        with patch('tenders.services._ai_gateway_json') as gateway:
            response = self.client.get(url)
        gateway.assert_not_called()
        self.assertEqual(response.json(), source_route_for(self.user, self.tender.pk, self.source.pk))
        from tenders.business_registry import execute_tool
        self.assertEqual(execute_tool('tender.item_route', self.user, {'tender_id': self.tender.pk, 'source_item_id': self.source.pk}), response.json())
        from scripts.inspect_tender_analysis import inspect_card_routes
        card = inspect_card_routes(self.tender)
        self.assertEqual(card['card_http_status'], 200)
        self.assertEqual(card['unique_route_links'], 1)
        self.assertEqual(card['route_endpoint_statuses'], [200])
        stranger = get_user_model().objects.create_user('stranger')
        with self.assertRaises(ValueError):
            source_route_for(stranger, self.tender.pk, self.source.pk)

    def test_failed_notification_without_cache_does_not_build_route(self):
        self.tender.notification_raw = {}; self.tender.save()
        job = self.create_job()
        with patch('tender_selection.services.notification_for', return_value=None), patch('tender_selection.services.extras_for'):
            _run_document_analysis(job.pk, router=self.router)
        job.refresh_from_db()
        self.assertEqual(job.status, 'partial')
        self.assertIn('извещение', job.error['message'])
        self.router.route.assert_not_called()

    def test_incomplete_notification_response_does_not_replace_saved_full_data(self):
        from .services import notification_for
        before = self.tender.notification_raw
        with patch('tender_selection.services.gosplan.fetch_notification', return_value={'source': {}}):
            self.assertEqual(notification_for(self.tender, force=True), before)
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.notification_raw, before)
        self.assertIn('неполные', self.tender.notification_error)

    def test_complete_cached_notification_is_not_refetched_on_every_click(self):
        self.tender.notification_raw['source']['purchaseResponsibleInfo'] = {'responsibleOrgInfo': {'fullName': 'Заказчик'}}
        self.tender.notification_raw['source']['attachmentsInfo']['attachmentInfo'] = [{'url': 'https://zakupki.gov.ru/synthetic-spec', 'fileName': 'ТЗ.docx'}]
        self.tender.save()
        notification, enrich = self.run_job(self.create_job())
        notification.assert_not_called()

    def test_route_question_remains_visible_after_commercial_projection_is_created(self):
        from decimal import Decimal
        from tenders.calculation_v2_pipeline import RouteDecision
        self.router.route.side_effect = lambda **kwargs: [RouteDecision(item.pk, (self.stage.pk,), Decimal('.5'), {}, True, 'Укажите цвет изделия.', 'missing_information', ('Цвет',)) for item in kwargs['items']]
        self.run_job(self.create_job())
        response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]), {'analysis_snapshot': '1', 'workspace': '1'})
        self.assertContains(response, 'data-product-route-context')
        self.assertContains(response, 'Укажите цвет изделия.')
        self.assertEqual(source_route_for(self.user, self.tender.pk, self.source.pk)['state'], 'ready')

    def test_full_card_snapshot_is_read_only_and_does_not_call_ai(self):
        self.run_job(self.create_job())
        with CaptureQueriesContext(connection) as queries, patch('tenders.services._ai_gateway_json') as gateway:
            response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]), {'analysis_snapshot': '1', 'full_card': '1', 'workspace': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-card-refresh="notification"')
        self.assertContains(response, f'id="product-source-{self.source.pk}"')
        self.assertContains(response, 'data-route-steps')
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))
        gateway.assert_not_called()


class ResilientIntakeFlowTests(TransactionTestCase):
    setUp = IntakeRefreshTests.setUp

    def create_job(self):
        with patch('threading.Thread'):
            result = refresh_document_analysis(self.user, self.tender.pk)
        return TenderComputeJob.objects.get(pk=result['job_id'])
    def test_unreadable_document_and_bad_model_reply_still_reach_saved_route(self):
        from tenders.analysis_presentation import resolve_tender_analysis_status
        from .models import DocumentPreview
        self.tender.notification_raw['source']['attachmentsInfo'] = {'attachmentInfo': [
            {'url': 'https://zakupki.gov.ru/unreadable', 'fileName': 'Протокол.pdf'}]}
        self.tender.save()
        DocumentPreview.objects.create(url='https://zakupki.gov.ru/unreadable', kind='pdf', html='<p data-document-warning="unreadable">Не прочитан</p>')
        job = self.create_job()
        with patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', return_value=({'items': []}, {})):
            _run_document_analysis(job.pk, router=self.router)
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review')
        self.assertFalse(job.error)
        self.assertEqual(job.diagnostics['refresh']['stage'], 'complete')
        self.assertEqual(job.diagnostics['stages']['routing']['state'], 'complete')
        from tenders.calculation_v2_pipeline import source_route_snapshots
        self.assertTrue(source_route_snapshots(self.tender))
        snapshots = source_route_snapshots(self.tender)
        self.assertTrue(all(route['state'] == 'ready' for route in snapshots.values()),
            {'routes': snapshots, 'gaps': job.diagnostics.get('analysis_gaps'), 'router_calls': str(self.router.route.call_args)})
        self.assertEqual(resolve_tender_analysis_status(self.tender).code, 'CHECKED_WITH_GAPS')
        self.assertTrue(job.diagnostics['analysis_gaps'])
        self.assertFalse(self.tender.estimates.exists())

    def test_provider_failure_retains_source_and_routes_with_available_information(self):
        from tenders.services import TenderAIError
        job = self.create_job()
        with patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=TenderAIError('Модель недоступна')):
            _run_document_analysis(job.pk, router=self.router)
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review')
        self.assertFalse(job.error)
        self.assertEqual(source_route_for(self.user, self.tender.pk, self.source.pk)['state'], 'ready')
        self.assertTrue(self.source.is_active)

    def test_document_only_notice_has_subject_without_invented_quantity(self):
        from tenders.calculation_v2_pipeline import ingest_source_items
        self.tender.title = 'Изготовление продукции по приложенной спецификации'
        self.tender.notification_raw = {'source': {'attachmentsInfo': {'attachmentInfo': [
            {'url': 'https://zakupki.gov.ru/spec', 'fileName': 'ТЗ.docx'}]}}}
        self.tender.save()
        source = ingest_source_items(self.tender)[0]
        self.assertEqual(source.original_text, self.tender.title)
        self.assertIsNone(source.quantity)
        self.assertEqual(source.provenance, {'kind': 'tender_subject', 'field': 'title'})
        self.assertFalse(source.requirements['characteristics'])


class LargeIntakeStageTests(TestCase):
    def test_batches_keep_all_positions_and_do_not_reuse_source_only_result(self):
        self._exercise_batches()

    def test_repartitioned_requests_reuse_individual_complete_records(self):
        self._exercise_batches(reuse=True)

    def test_truncated_reply_reuses_only_closed_in_scope_records(self):
        self._exercise_batches(reuse='truncated')

    def test_conflicting_cached_duplicates_are_requested_again(self):
        self._exercise_batches(reuse='conflict')

    def _exercise_batches(self, *, reuse=False):
        from decimal import Decimal
        from .models import Tender
        from .services import _staged_document_analysis, _staged_input_fingerprint
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, ingest_source_items
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        tender = Tender.objects.create(purchase_number='large-stage', title='Товары', notification_raw=notification([raw_item(f'Товар {i}', '1') for i in range(21)], documents=[{'url': 'https://zakupki.gov.ru/large-spec', 'fileName': 'spec.docx'}]))
        from .models import DocumentPreview
        DocumentPreview.objects.create(url='https://zakupki.gov.ru/large-spec', filename='spec.docx', kind='docx', html=''.join(f'<p>Товар {i}</p>' for i in range(21)))
        sources = ingest_source_items(tender)
        engine = GatewayDocumentEnricher(max_cost_rub=Decimal('6'))
        previous = TenderComputeJob.objects.create(tender=tender, status='needs_review', diagnostics={
            'staged_input_fingerprint': _staged_input_fingerprint(tender, engine), 'enrichment_state': 'no_change',
            'stages': {name: {'state': 'complete', 'outcome': 'source_only', 'result': []} for name in ('structure','national_regime','tz')}})
        if reuse:
            for chunk in range(2):
                previous.diagnostics['stages'][f'structure:{chunk + 1}'] = {'state': 'pending_validation', 'result': [
                    {'source_id': source.pk, 'kind': 'finished', 'name': source.original_text, 'reason': 'Один товар',
                     'evidence': [{'doc_id': 1, 'quote': source.original_text}],
                     'goods': [{'name': source.original_text, 'quantity_per_parent': 1, 'unit': source.unit}]}
                    for source in sources[chunk * 10:(chunk + 1) * 10]]}
            if reuse == 'truncated':
                import json
                for chunk in range(2):
                    segment = previous.diagnostics['stages'][f'structure:{chunk + 1}']
                    rows = segment.pop('result')
                    segment.update(state='failed', requested_keys=[row['source_id'] for row in rows],
                        incomplete_response={'finish_reason': 'length', 'content': json.dumps({'items': rows})[:-2] + ', {"source_id":'})
            elif reuse == 'conflict':
                import copy
                conflict = copy.deepcopy(previous.diagnostics['stages']['structure:1']['result'][0])
                conflict['reason'] = 'Другое толкование'
                previous.diagnostics['stages']['structure:1']['result'].append(conflict)
            previous.save()
        job = TenderComputeJob.objects.create(tender=tender, status='running')
        by_id = {source.pk: source for source in sources}
        def answer(_job, stage, instruction, task, **kwargs):
            if stage.startswith('structure'):
                if len(task['requested_source_ids']) > 10:
                    _job.diagnostics['stages'][stage] = {'state': 'failed', 'provider_call_happened': False}
                    raise ValueError('Preflight budget refusal; no provider call')
                rows = [{'source_id': pk, 'kind': 'finished', 'name': by_id[pk].original_text, 'reason': 'Один товар', 'evidence': [{'doc_id': 1, 'quote': by_id[pk].original_text}], 'goods': [{'name': by_id[pk].original_text, 'quantity_per_parent': 1, 'unit': by_id[pk].unit}]} for pk in task['requested_source_ids']]
            elif stage.startswith('national_regime'):
                rows = [{'key': good['key'], 'status': 'unknown', 'basis': []} for good in task['goods']]
            else:
                rows = [{'key': good['key'], 'characteristics': []} for good in task['goods']]
            return rows, {'state': 'pending_validation', 'result': rows, 'cost_rub': '0'}
        with patch('tender_selection.services.documents_html'), patch.object(engine, 'ask_stage', side_effect=answer) as ask:
            _staged_document_analysis(job, engine)
        self.assertEqual(len(job.diagnostics['stages']['structure']['result']), 21)
        self.assertNotIn('document_analysis_reused', job.diagnostics)
        counts = [len(call.args[3]['requested_source_ids']) for call in ask.call_args_list if call.args[1].startswith('structure')]
        if reuse:
            self.assertEqual(counts, [2] if reuse == 'conflict' else [1])
        else:
            self.assertEqual(len(job.diagnostics['stages']['structure']['result']), len(sources))
            self.assertGreater(len(counts), 1)
        self.assertEqual(len(job.diagnostics['stages']['tz']['result']), 21)
        self.assertEqual(job.diagnostics['analysis_gaps'], [])
        self.assertEqual(len(engine.notification_items), 21)
        self.assertIn('source_context', __import__('json').loads(engine.shared_context))
        import json
        selected = [sources[0].pk, sources[1].pk]
        with patch('tenders.services._ai_gateway_json', return_value=({'items': []}, {'prompt_tokens': 1, 'completion_tokens': 1})) as gateway:
            engine.ask_stage(job, 'scope_probe', 'Read', {'requested_source_ids': selected}, output_tokens=200)
        task = json.loads(gateway.call_args.args[0].split('\n', 1)[1])
        self.assertEqual([row['source_id'] for row in task['notification_items']], selected)
        self.assertEqual([row['source_id'] for row in task['working_items']], selected)
        raw = tender.notification_raw['source']['notificationInfo']['purchaseObjectsInfo']['notDrugPurchaseObjectsInfo']['purchaseObject']
        self.assertEqual([row['value'] for row in task['notification_items']], raw[:2])
        self.assertTrue(all(job.diagnostics['stages'][name]['state'] == 'complete' for name in ('structure','national_regime','tz')))

    def test_cached_whole_product_facts_do_not_move_to_new_kit_components(self):
        from .models import Tender, DocumentPreview
        from .services import _staged_document_analysis, _staged_input_fingerprint
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, ingest_source_items
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        tender = Tender.objects.create(purchase_number='cache-decomposition', notification_raw=notification([raw_item('Товар', '1')], documents=[{'url': 'https://zakupki.gov.ru/cache-spec', 'fileName': 'spec.docx'}]))
        DocumentPreview.objects.create(url='https://zakupki.gov.ru/cache-spec', kind='docx', html='<p>Товар содержит ручку и коробку.</p><p>Материал: картон</p>')
        source = ingest_source_items(tender)[0]
        engine = GatewayDocumentEnricher(max_cost_rub='5')
        fingerprint = _staged_input_fingerprint(tender, engine)
        row = {'source_id': source.pk, 'kind': 'finished', 'name': 'Товар', 'reason': 'Один товар', 'evidence': [{'doc_id': 1, 'quote': 'Товар содержит ручку и коробку.'}], 'goods': [{'name': 'Товар', 'unit': source.unit, 'quantity_per_parent': 1}]}
        TenderComputeJob.objects.create(tender=tender, status='needs_review', diagnostics={'staged_input_fingerprint': fingerprint,
            'stages': {'structure': {'state': 'complete', 'result': [row]}, 'tz:1': {'state': 'complete', 'result': [{'key': f'{source.pk}:0', 'characteristics': [{'name': 'Материал', 'value': 'картон', 'resolution': 'new', 'baseline_refs': [], 'doc_id': 1, 'quote': 'Материал: картон'}]}]}}})
        current_structure = {**row, 'kind': 'kit', 'reason': 'Два самостоятельных изделия', 'goods': [{'name': 'Ручка', 'unit': source.unit, 'quantity_per_parent': 1}, {'name': 'Коробка', 'unit': source.unit, 'quantity_per_parent': 1}]}
        TenderComputeJob.objects.create(tender=tender, status='needs_review', diagnostics={'staged_input_fingerprint': fingerprint,
            'stages': {'structure': {'state': 'complete', 'result': [current_structure]}}})
        job = TenderComputeJob.objects.create(tender=tender, status='running')
        def answer(_job, stage, instruction, task, **kwargs):
            self.assertEqual(stage, 'tz')
            self.assertEqual(len(task['goods']), 2)
            rows = [{'key': good['key'], 'characteristics': []} for good in task['goods']]
            return rows, {'state': 'pending_validation', 'result': rows, 'cost_rub': '0'}
        with patch('tender_selection.services.documents_html'), patch.object(engine, 'ask_stage', side_effect=answer) as ask:
            _staged_document_analysis(job, engine)
        ask.assert_called_once()
        self.assertEqual(job.diagnostics['analysis_gaps'], [])

    def test_failed_structure_does_not_replace_previous_verified_proposals(self):
        from .models import Tender
        from .services import _staged_document_analysis
        from tenders.models import TenderSourceItem
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, ingest_source_items
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        tender = Tender.objects.create(purchase_number='failed-structure-preservation', notification_raw=notification([raw_item('Товар', '1')]))
        source = ingest_source_items(tender)[0]
        prior = TenderSourceItem.objects.create(tender=tender, parent=source, source_key='verified-prior', source_type='document_proposal', is_active=False,
            original_text='Товар', requirements={'characteristics': [{'name': 'Материал', 'value': 'металл'}]})
        job = TenderComputeJob.objects.create(tender=tender, status='running')
        engine = GatewayDocumentEnricher(max_cost_rub='1')
        with patch('tender_selection.services.documents_html'), patch.object(engine, 'ask_stage', side_effect=ValueError('Preflight blocked')):
            result = _staged_document_analysis(job, engine)
        prior.refresh_from_db()
        self.assertEqual(prior.source_type, 'document_proposal')
        self.assertEqual(prior.requirements['characteristics'][0]['value'], 'металл')
        self.assertEqual(result['created'], [])
        self.assertEqual(result['state'], 'structure_incomplete')
        self.assertEqual(job.diagnostics['stages']['tz']['outcome'], 'source_only')

    def test_context_compaction_preserves_full_original_data(self):
        import json
        from tenders.calculation_v2_pipeline import compact_intake_context
        text = 'Точное исходное требование: 10 ≤ значение < 20. ' * 20
        original = {'notification': {'items': [{'name': str(i), 'value': text} for i in range(400)]}, 'documents': [{'paragraphs': text}]}
        encoded = compact_intake_context(original)
        packed = json.loads(encoded)
        self.assertIn('shared_texts', packed)
        def expand(value):
            if isinstance(value, dict):
                if set(value) == {'$text'}:
                    return packed['shared_texts'][value['$text']]
                return {key: expand(child) for key,child in value.items()}
            if isinstance(value, list):
                return [expand(child) for child in value]
            return value
        self.assertEqual({key: expand(packed[key]) for key in original}, original)
        self.assertLess(len(encoded), len(json.dumps(original, ensure_ascii=False)) / 2)


class AcceptedRevisionCacheTests(TestCase):
    def test_cached_accepted_ids_follow_only_unambiguous_supersession(self):
        from tenders.calculation_v2_pipeline import accepted_document_source_aliases
        from tenders.models import TenderSourceItem
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, ingest_source_items
        from tenders.test_calculation_v2_pipeline import notification, raw_item
        from .models import Tender
        tender = Tender.objects.create(purchase_number='lineage-cache', notification_raw=notification([raw_item('Набор', '1'), raw_item('Другой набор', '1')]))
        a, b = ingest_source_items(tender)
        def item(key, parent, active, older=None):
            return TenderSourceItem.objects.create(tender=tender, parent=parent, supersedes=older, source_key=key,
                source_type='document_extraction', original_text='Короб', quantity=1, unit='шт', is_active=active)
        old = item('old', a, False)
        current = item('new', a, True, old)
        other = item('other', b, True)
        engine = GatewayDocumentEnricher()
        engine.stage_sources = {a.pk: a, b.pk: b}
        engine.accepted_sources = {current.pk: current, other.pk: other}
        engine.accepted_source_aliases = accepted_document_source_aliases(tender, engine.accepted_sources)
        row = {'source_id': a.pk, 'kind': 'finished', 'goods': [{'accepted_source_item_id': old.pk}]}
        self.assertEqual(engine.rebase_cached_structure(row, accepted_only=True)['goods'][0]['accepted_source_item_id'], current.pk)
        self.assertEqual(row['goods'][0]['accepted_source_item_id'], old.pk)
        self.assertIsNone(engine.rebase_cached_structure({**row, 'source_id': b.pk}))
        second = item('ambiguous', a, True, old)
        engine.accepted_sources[second.pk] = second
        engine.accepted_source_aliases = accepted_document_source_aliases(tender, engine.accepted_sources)
        self.assertIsNone(engine.rebase_cached_structure(row))

    def test_pricing_columns_are_not_specification_requirements(self):
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
        engine = GatewayDocumentEnricher()
        self.assertTrue(engine.commercial_specification_field('Цена за единицу, руб.'))
        self.assertTrue(engine.commercial_specification_field('Стоимость позиции, руб.'))
        self.assertFalse(engine.commercial_specification_field('Материал'))
        self.assertFalse(engine.commercial_specification_field('Толщина, мм'))
