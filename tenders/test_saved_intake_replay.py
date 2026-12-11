"""Optional local replay of a SELECT-only TEST snapshot. Snapshots stay outside Git."""
import json
import os
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core import serializers
from django.core.management.color import no_style
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from tender_selection.models import DocumentPreview, Tender
from tender_selection.services import _run_document_analysis
from .routes import source_route_snapshots
from .tender_data import _active_source_ancestors
from .models import ComponentRoutePlan, TenderComputeJob, TenderSourceItem


@skipUnless(os.getenv('PSADMIN_OFFLINE_REPLAY_FILE'), 'Requires an explicitly supplied local saved snapshot')
@override_settings(CALCULATION_V2_SOURCE_MEMORY_ENABLED=True, CALCULATION_V2_PREPARATION_ENABLED=False)
class SavedIntakeReplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.snapshot = json.loads(Path(os.environ['PSADMIN_OFFLINE_REPLAY_FILE']).read_text())
        loaded_models = set()
        with connection.constraint_checks_disabled():
            for record in serializers.deserialize('json', json.dumps(cls.snapshot['fixtures'])):
                for field in record.object._meta.fields:
                    if (getattr(field, 'auto_now', False) or getattr(field, 'auto_now_add', False)) and getattr(record.object, field.attname) is None:
                        setattr(record.object, field.attname, timezone.now())
                record.save()
                loaded_models.add(type(record.object))
        connection.check_constraints()
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), loaded_models):
                cursor.execute(sql)

    def test_complete_chain_preserves_saved_sources_facts_and_routes_across_tenders(self):
        answers = {int(key): value for key, value in self.snapshot['owner_answers'].items()}
        reports = []
        # Only responses already stored in stage caches may be reused. A missing saved
        # answer stays missing; this replay never invents a route or calls a provider.
        with (patch('threading.Thread'), patch('urllib.request.urlopen', side_effect=AssertionError('Offline replay')),
             override_settings(CALCULATION_V2_CONTEXT_LIMITS=self.snapshot['context_limits']),
             patch('tenders.gateway_budget.model_catalog', return_value=self.snapshot['model_catalog']),
             patch('tender_selection.services.documents_html'), patch('tender_selection.services.extras_for'),
             patch('tender_selection.services._refresh_intake_profile', return_value='review'),
             patch('tenders.routes._knowledge_for', return_value=self.snapshot['knowledge']),
             patch('tenders.routes._route_owner_answer_map', side_effect=lambda sources: {source.pk: answers.get(source.pk, []) for source in sources}),
             patch('tenders.services._ai_gateway_json', return_value=({'items': []}, {})) as gateway):
            for tender in Tender.objects.filter(pk__in=self.snapshot['tender_ids']).order_by('pk'):
                with self.subTest(tender=tender.purchase_number):
                    before_sources = set(TenderSourceItem.objects.filter(tender=tender).values_list('pk', flat=True))
                    inactive_ancestors = set(TenderSourceItem.objects.filter(pk__in=_active_source_ancestors(tender),
                        is_active=False).values_list('pk', flat=True))
                    before_routes = {plan.pk: list(plan.steps.values_list('pk', 'process_id', 'position'))
                        for plan in ComponentRoutePlan.objects.filter(commercial_item__tender=tender)}
                    before_facts = {preview.pk: preview.extraction.get('facts', {}) for preview in
                        DocumentPreview.objects.filter(tender_versions__tender=tender).distinct()}
                    calls_before = gateway.call_count
                    ready_before = {row['plan_id'] for row in source_route_snapshots(tender).values() if row['state'] == 'ready'}
                    job = TenderComputeJob.objects.create(tender=tender, version='v2-intake-refresh', trigger='manual_document_refresh')
                    with patch('tender_selection.services.notification_for', return_value=tender.notification_raw):
                        _run_document_analysis(job.pk)
                    job.refresh_from_db()
                    self.assertFalse(job.error, {'number': tender.purchase_number, 'error': job.error})
                    self.assertIn('routing', job.diagnostics['stages'])
                    self.assertTrue(before_sources <= set(TenderSourceItem.objects.filter(tender=tender).values_list('pk', flat=True)))
                    self.assertFalse(TenderSourceItem.objects.filter(pk__in=inactive_ancestors, is_active=True).exists())
                    for pk, steps in before_routes.items():
                        self.assertEqual(list(ComponentRoutePlan.objects.get(pk=pk).steps.values_list('pk', 'process_id', 'position')), steps)
                    for pk, facts in before_facts.items():
                        after = DocumentPreview.objects.get(pk=pk).extraction.get('facts', {})
                        self.assertTrue(all(after.get(key) == value for key, value in facts.items()))
                    routes = source_route_snapshots(tender)
                    self.assertTrue(ready_before <= {row['plan_id'] for row in routes.values() if row['state'] == 'ready'})
                    ready_components = set(ComponentRoutePlan.objects.filter(pk__in=[row['plan_id'] for row in routes.values()
                        if row['state'] == 'ready']).values_list('component_id', flat=True))
                    first_calls = gateway.call_count - calls_before
                    repeat = TenderComputeJob.objects.create(tender=tender, version='v2-intake-refresh',
                        trigger='manual_document_refresh', diagnostics={'routes_only': True})
                    repeat_calls = gateway.call_count
                    _run_document_analysis(repeat.pk)
                    repeat.refresh_from_db()
                    self.assertFalse(repeat.error)
                    for call in gateway.call_args_list[repeat_calls:]:
                        task = json.loads(call.args[0].rsplit('\n', 1)[1])
                        self.assertFalse(ready_components.intersection(row['component_id'] for row in task.get('items', [])))
                    reports.append({'tender': tender.purchase_number, 'status': job.status,
                        'routes': {state: sum(row['state'] == state for row in routes.values()) for state in {row['state'] for row in routes.values()}},
                        'saved_plans_preserved': len(before_routes), 'missing_saved_responses': first_calls,
                        'route_repeat_missing_responses': gateway.call_count - repeat_calls,
                        'routing_reused': job.diagnostics.get('routing_reused_count', 0), 'gaps': len(job.diagnostics.get('analysis_gaps', [])),
                        'issues': [{'stage': gap.get('stage'), 'reason': gap.get('reason', '')} for gap in job.diagnostics.get('analysis_gaps', [])]})
        report_path = os.environ.get('PSADMIN_OFFLINE_REPLAY_REPORT')
        if report_path:
            Path(report_path).write_text(json.dumps({'reports': reports, 'paid_calls': 0}, ensure_ascii=False, indent=2))


    def test_saved_risk_from_actual_reading_without_document_fetch(self):
        """Replay the original saved reading on a disposable database, no synthetic evidence."""
        from copy import deepcopy
        from tenders.document_evidence import risk_reading_context
        from tenders.calculation_v2_pipeline import GatewayDocumentEnricher
        from tenders.services import TenderAIError
        from functools import partial
        from tender_selection.services import _interpret_saved_risk
        from tender_selection.risk_assessment import refresh_risk_from_conditions, condition_excerpts
        from .models import TenderCommercialItem, CalculationComponent, ComponentOperationStep
        reports = []
        for tender in Tender.objects.filter(pk__in=self.snapshot['tender_ids']).order_by('pk'):
            prior = next((job for job in tender.v2_compute_jobs.order_by('-pk')
                          if (job.diagnostics.get('source_reading') or {}).get('storage') == 'documents'
                          and (job.diagnostics.get('source_reading') or {}).get('records')), None)
            if prior is None:
                continue
            with self.subTest(tender=tender.purchase_number):
                def identities():
                    return {
                        'goods': list(TenderCommercialItem.objects.filter(tender=tender).order_by('pk').values_list('pk', 'status')),
                        'components': list(CalculationComponent.objects.filter(commercial_item__tender=tender).order_by('pk').values_list('pk', 'commercial_item_id', 'source_item_id')),
                        'plans': list(ComponentRoutePlan.objects.filter(commercial_item__tender=tender).order_by('pk').values_list('pk', 'component_id')),
                        'steps': list(ComponentOperationStep.objects.filter(route_plan__commercial_item__tender=tender).order_by('pk').values_list('pk', 'route_plan_id', 'process_id')),
                    }
                before = identities()
                reading = deepcopy(prior.diagnostics['source_reading'])
                job = TenderComputeJob.objects.create(tender=tender, version='v2-intake-refresh',
                    trigger='offline_saved_risk_replay', diagnostics={
                        'source_reading': deepcopy(reading),
                        'stages': {key: deepcopy(value) for key, value in prior.diagnostics.get('stages', {}).items()
                                   if key in {'documents', 'source_reading', 'source_binding'}},
                        'analysis_gaps': [deepcopy(gap) for gap in prior.diagnostics.get('analysis_gaps', [])
                                          if gap.get('stage') in {'documents', 'source_reading', 'source_binding'}],
                    })
                resolved = risk_reading_context(tender, job)
                self.assertIsNotNone(resolved, 'Saved reading references are missing')
                context, covered = resolved
                excerpts = condition_excerpts(tender, job, context=context)
                # A cache miss is an unresolved fact, not an invented answer.
                # The actual shared executor may use its exact saved stage cache.
                with (patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')),
                      patch('urllib.request.urlopen', side_effect=AssertionError('Network forbidden')),
                      patch('tender_selection.services.documents_html', side_effect=AssertionError('Repeated document fetch')),
                      patch('tenders.gateway_budget.model_catalog', return_value=self.snapshot['model_catalog']),
                      override_settings(CALCULATION_V2_CONTEXT_LIMITS=self.snapshot['context_limits']),
                      patch('tenders.services._ai_gateway_json', side_effect=TenderAIError('Offline replay: no saved answer for this request')) as gateway):
                    engine = GatewayDocumentEnricher(model=(prior.diagnostics.get('stages', {}).get('risk') or {}).get('model'))
                    refresh_risk_from_conditions(job, partial(_interpret_saved_risk, engine))
                tender.refresh_from_db()
                self.assertEqual(before, identities())
                prior.refresh_from_db()
                self.assertEqual(prior.diagnostics['source_reading'], reading)
                facts = tender.risk_assessment.get('risk_facts', {})
                for field, proofs in tender.risk_assessment.get('risk_basis', {}).items():
                    self.assertIn(field, facts)
                    self.assertTrue(proofs)
                    self.assertTrue(all(proof.get('quote') for proof in proofs))
                stage = job.diagnostics.get('stages', {}).get('risk', {})
                reports.append({'number': tender.purchase_number, 'original_job': prior.pk,
                    'read': reading.get('read'), 'total': reading.get('total'),
                    'assigned': len(reading.get('assignments') or []),
                    'risk_excerpts': len(excerpts), 'risk_coverage': covered,
                    'risk_fields': sorted(facts), 'documented_fields': sorted(tender.risk_assessment.get('risk_basis', {})),
                    'risk_state': stage.get('state'), 'risk_level': tender.risk_assessment.get('risk_level'),
                    'unresolved': stage.get('unresolved_fields', []),
                    'missing_cached_responses': gateway.call_count, 'paid_calls': 0,
                    'identities_preserved': True,
                    'accepted': bool(covered and stage.get('state') == 'complete'
                                     and facts.get('documents_sufficient') is True
                                     and tender.risk_assessment.get('risk_basis')
                                     and not gateway.call_count)})
        self.assertTrue(reports, 'No real saved document-reading case in the supplied snapshot')
        report_path = os.environ.get('PSADMIN_OFFLINE_REPLAY_REPORT')
        if report_path:
            Path(report_path).write_text(json.dumps({'risk_replays': reports, 'paid_calls': 0}, ensure_ascii=False, indent=2))
        print(json.dumps({'risk_replays': reports, 'paid_calls': 0}, ensure_ascii=False))
        self.assertTrue(all(report['accepted'] for report in reports),
                        'Actual saved-case acceptance is incomplete; see the risk replay report')
