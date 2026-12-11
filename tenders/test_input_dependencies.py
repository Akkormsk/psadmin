from copy import deepcopy
from decimal import Decimal
from unittest.mock import Mock, patch

from django.test import TestCase

from tender_selection.services import decide_document_proposals, push_to_estimate, risk_assessment_for
from tender_selection.risk_assessment import _save_risk_result
from . import test_document_components as fixtures
from .calculation_v2_pipeline import RouteDecision, route_tender_batch
from .routes import source_route_snapshots
from .models import ComponentRoutePlan, ProcessDefinition, TenderAnalysis, TenderComputeJob, TenderComputeWorkUnit, TenderEstimate
from .input_freshness import estimate_input_status


class InputDependenciesSmokeTests(TestCase):
    setUp = fixtures.DocumentComponentAcceptanceTests.setUp
    row = fixtures.DocumentComponentAcceptanceTests.row
    stage = fixtures.DocumentComponentAcceptanceTests.stage

    def prepare(self):
        process = ProcessDefinition.objects.create(name='Изготовление')
        self.router = Mock(cost_rub=0, diagnostics={})
        self.router.route.side_effect = lambda **kwargs: [RouteDecision(item.pk, (process.pk,), Decimal('.9'), {}) for item in kwargs['items']]
        job = TenderComputeJob.objects.create(tender=self.tender, status='ready')
        route_tender_batch(job, self.router)
        self.old_plan = ComponentRoutePlan.objects.filter(component__source_item=self.parents[0]).get()
        self.old_step = self.old_plan.steps.get()
        TenderComputeWorkUnit.objects.create(job=job, component=self.old_plan.component, operation_step=self.old_step,
            engine_key='saved', dedupe_key='saved', input_fingerprint='saved', result={'cost': '500'})
        self.estimate = TenderEstimate.objects.get(pk=push_to_estimate(self.tender, self.admin))
        import json
        from .estimate_actions import persist_tender_estimate
        from .models import TenderSettings
        lines = [{'id': line.pk, 'name': line.name, 'quantity': str(line.quantity), 'nmck_unit': str(line.nmck_unit),
            'material_unit': str(line.nmck_unit / 2), 'application_unit': '0', 'logistics_unit': '0', 'requirements': line.requirements}
            for line in self.estimate.lines.all()]
        self.estimate, error, _ = persist_tender_estimate(self.admin, {'tender_number': self.estimate.tender_number,
            'name': self.estimate.name, 'lines_json': json.dumps(lines)}, self.estimate, TenderSettings.objects.get(pk=1))
        self.assertIsNone(error)
        self.old_summary = deepcopy(self.estimate.summary_snapshot)
        _save_risk_result(self.tender, {'risk_factors': [], 'risk_facts': {'documents_sufficient': True}, 'legal_risks': 'Прежняя оценка'}, ['ТЗ'])

    def test_accepted_changes_mark_inputs_without_rewriting_saved_prices(self):
        self.prepare()
        self.assertEqual(estimate_input_status(self.estimate)['state'], 'current')
        proposal = self.stage([self.row(self.parents[0], relationship='enrich', quantity=100)])['created'][0]
        decide_document_proposals(self.admin, self.tender.pk, self.parents[0].pk, 'accept', schedule_routes=False)
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot, self.old_summary)
        self.assertEqual(estimate_input_status(self.estimate)['state'], 'stale')
        financial_state = estimate_input_status(self.estimate)['financial_state']
        self.assertEqual(self.estimate.display_status(), 'Готово' if financial_state == 'current' else 'Требует проверки')
        self.assertEqual(self.estimate.is_active_task(), financial_state != 'current')
        self.assertEqual(self.estimate.input_status_label(), estimate_input_status(self.estimate)['label'])
        self.tender.refresh_from_db()
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Automatic paid assessment')) as gateway, \
                patch('tender_selection.services.documents_html', side_effect=AssertionError('Unexpected document read')) as reader:
            risk = risk_assessment_for(self.tender)
        gateway.assert_not_called()
        reader.assert_not_called()
        self.assertTrue(risk['stale'])
        self.assertEqual(risk['legal_risks'], 'Прежняя оценка')
        self.assertFalse(TenderAnalysis.objects.filter(tender=self.tender, kind='risk', is_current=True).exists())
        self.assertEqual(source_route_snapshots(self.tender)[proposal.pk]['state'], 'stale')
        from django.urls import reverse
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Paid read')):
            response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]))
        self.assertNotContains(response, 'Сохранённые товары и суммы')
        self.assertEqual(response.context['product_calculation']['input_status']['state'], 'stale')
        self.assertEqual(response.context['product_calculation']['editable'], financial_state == 'current')

    def test_route_refresh_keeps_existing_operations_and_saved_work_unit(self):
        self.prepare()
        self.stage([self.row(self.parents[0], relationship='enrich', quantity=100)])
        decide_document_proposals(self.admin, self.tender.pk, self.parents[0].pk, 'accept', schedule_routes=False)
        job = TenderComputeJob.objects.create(tender=self.tender, status='ready')
        route_tender_batch(job, self.router)
        newest = ComponentRoutePlan.objects.filter(component_id=self.old_plan.component_id).latest('pk')
        self.assertEqual(newest.pk, self.old_plan.pk)
        self.assertEqual(self.old_plan.steps.get().pk, self.old_step.pk)
        self.assertTrue(TenderComputeWorkUnit.objects.filter(operation_step=self.old_step, result={'cost': '500'}).exists())

    def test_reject_does_not_invalidate_accepted_inputs(self):
        self.prepare()
        self.stage([self.row(self.parents[0], relationship='enrich', quantity=100)])
        decide_document_proposals(self.admin, self.tender.pk, self.parents[0].pk, 'reject', schedule_routes=False)
        self.assertEqual(estimate_input_status(self.estimate)['state'], 'current')
        self.tender.refresh_from_db()
        self.assertFalse(self.tender.risk_assessment.get('stale'))

    def test_response_to_old_inputs_cannot_publish_as_current_risk(self):
        self.prepare()
        self.stage([self.row(self.parents[0], relationship='enrich', quantity=100)])
        previous = TenderAnalysis.objects.get(tender=self.tender, kind='risk', is_current=True)
        from tender_selection.risk_assessment import refresh_risk_from_conditions
        # Legacy saved excerpt without inline metadata follows the common
        # interpretation path. Use the actual persisted conditions and writer.
        quote = 'Срок исполнения — 30 календарных дней.'
        self.tender.refresh_from_db()
        self.tender.conditions = {'conditions': [{'document': {'name': 'ТЗ'},
            'section': 'Срок исполнения', 'facts': [{'quote': quote}]}]}
        self.tender.save(update_fields=['conditions'])
        job = TenderComputeJob.objects.create(tender=self.tender, status='ready',
            diagnostics={'source_reading': {'complete': True}})
        enricher = Mock()

        def answer(job_arg, stage, instruction, task, **kwargs):
            self.assertEqual(stage, 'risk')
            self.assertEqual(task['excerpts'][0]['quote'], quote)
            # Change a genuine risk input during interpretation, not an
            # unrelated accepted product. Publication must still reject it.
            self.tender.notification_raw = {**self.tender.notification_raw, 'test_revision': 'new-notice'}
            self.tender.save(update_fields=['notification_raw'])
            from .tender_data import mark_tender_inputs_changed
            mark_tender_inputs_changed(self.tender)
            return [{'facts': {'execution_days': 30}, 'basis': {'execution_days': ['1']}}], {'cost_rub': '0'}

        enricher.ask_stage.side_effect = answer
        with patch('tenders.services._ai_gateway_json', side_effect=AssertionError('Unexpected paid call')), \
                patch('tender_selection.services.documents_html', side_effect=AssertionError('Unexpected document read')):
            refresh_risk_from_conditions(job, enricher.ask_stage)
        enricher.ask_stage.assert_called_once()
        self.assertEqual(job.diagnostics['stages']['risk']['state'], 'partial')
        self.tender.refresh_from_db()
        result = risk_assessment_for(self.tender)
        self.assertTrue(result['stale'])
        self.assertEqual(result['legal_risks'], 'Прежняя оценка')
        self.assertFalse(TenderAnalysis.objects.filter(tender=self.tender, kind='risk', is_current=True).exists())
        # The next current first-pass reading already contains typed evidence.
        # Publication must succeed without a second semantic request.
        self.tender.conditions = {'conditions': [{'document': {'name': 'ТЗ'},
            'section': 'Срок исполнения', 'facts': [{'quote': quote}],
            'risk_values': {'execution_days': {'value': 30, 'quote': quote}}}]}
        self.tender.save(update_fields=['conditions'])
        next_job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'source_reading': {'complete': True}})
        no_ai = Mock()
        no_ai.ask_stage.side_effect = AssertionError('First-pass evidence must not be interpreted again')
        refresh_risk_from_conditions(next_job, no_ai.ask_stage)
        no_ai.ask_stage.assert_not_called()
        self.assertEqual(next_job.diagnostics['stages']['risk']['state'], 'complete')
        latest = TenderAnalysis.objects.get(tender=self.tender, kind='risk', is_current=True)
        self.assertEqual(latest.supersedes_id, previous.pk)
        self.assertEqual(latest.result['risk_facts']['execution_days'], 30)

    def test_reading_freshness_is_read_only_and_preserves_archive(self):
        from django.db import connection
        self.prepare()
        def select_only(execute, sql, params, many, context):
            self.assertTrue(sql.lstrip().upper().startswith('SELECT'), sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(select_only):
            self.assertEqual(estimate_input_status(self.estimate)['state'], 'current')
        self.tender.status = self.tender.DISMISSED
        self.tender.save(update_fields=['status'])
        with connection.execute_wrapper(select_only):
            estimate_input_status(self.estimate)
        self.estimate.refresh_from_db()
        self.assertEqual(self.estimate.summary_snapshot, self.old_summary)

    def test_completed_job_inputs_are_not_overwritten_by_route_rebuild(self):
        self.prepare()
        line = self.old_plan.component.compute_lines.get()
        line.result = {'cost': '500'}
        line.status = 'ready'
        line.save(update_fields=['result', 'status'])
        saved_inputs = deepcopy(line.input_snapshot)
        self.parents[0].requirements = {'characteristics': [{'name': 'Материал', 'value': 'металл'}]}
        self.parents[0].save(update_fields=['requirements'])
        job = line.job
        decisions = route_tender_batch(job, self.router)
        line.refresh_from_db()
        self.old_plan.refresh_from_db()
        self.estimate.refresh_from_db()
        self.assertNotIn(self.old_plan.component_id, {decision.component_id for decision in decisions})
        self.assertEqual(line.input_snapshot, saved_inputs)
        self.assertEqual(line.result, {'cost': '500'})
        self.assertEqual(line.status, 'ready')
        self.assertEqual(self.old_plan.status, 'stale')
        self.assertEqual(self.old_plan.steps.get().pk, self.old_step.pk)
        self.assertEqual(ComponentRoutePlan.objects.filter(component=self.old_plan.component).count(), 1)
        self.assertEqual(source_route_snapshots(self.tender)[self.parents[0].pk]['state'], 'stale')
        self.assertEqual(estimate_input_status(self.estimate)['state'], 'stale')
        self.assertTrue(any('прежним требованиям' in gap.get('reason', '')
                            for gap in job.diagnostics.get('analysis_gaps', [])))

    def test_verified_absence_requires_full_coverage_and_keeps_notice_facts(self):
        from tender_selection.risk_assessment import refresh_risk_from_conditions
        self.tender.refresh_from_db()
        self.tender.conditions = {'conditions': [{'document': {'name': 'ТЗ'}, 'facts': [{'quote': 'Срок — 30 дней.'}], 'risk_values': {'execution_days': {'value': 30, 'quote': 'Срок — 30 дней.'}}}]}
        self.tender.save(update_fields=['conditions'])
        no_ai = Mock()
        no_ai.ask_stage.side_effect = AssertionError('Saved typed evidence should not be read again')
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'source_reading': {'complete': True}, 'stages': {'source_binding': {'state': 'partial'}}})
        refresh_risk_from_conditions(job, no_ai.ask_stage)
        self.tender.refresh_from_db()
        self.assertNotIn('samples', self.tender.risk_assessment['risk_facts'])
        job = TenderComputeJob.objects.create(tender=self.tender, diagnostics={'source_reading': {'complete': True}, 'stages': {'source_binding': {'state': 'complete'}}})
        refresh_risk_from_conditions(job, no_ai.ask_stage)
        self.tender.refresh_from_db()
        self.assertEqual(self.tender.risk_assessment['risk_facts']['samples'], 'none')
        self.assertEqual(self.tender.risk_assessment['risk_absence']['samples'], 'not_found_in_checked_documents')
        self.assertEqual(self.tender.risk_error, '')
        no_ai.ask_stage.assert_not_called()


    def test_accepted_document_revision_does_not_change_working_ids_or_financial_identity(self):
        self.prepare()
        old_source = self.parents[0]
        line = self.estimate.lines.get(commercial_item=self.old_plan.commercial_item)
        original = (line.pk, line.commercial_item_id, self.old_plan.component_id, self.old_plan.pk, self.old_step.pk)
        self.stage([self.row(old_source, relationship='enrich', quantity=100)])
        decide_document_proposals(self.admin, self.tender.pk, old_source.pk, 'accept', schedule_routes=False)
        line.refresh_from_db()
        self.old_plan.refresh_from_db()
        self.assertEqual((line.pk, line.commercial_item_id, self.old_plan.component_id, self.old_plan.pk, self.old_plan.steps.get().pk), original)
        self.assertNotEqual(self.old_plan.component.source_item_id, old_source.pk)
        self.assertEqual(estimate_input_status(self.estimate, financial_only=True)['financial_state'], 'current')
        self.assertEqual(self.estimate.lines.get(pk=line.pk).quantity, line.quantity)
