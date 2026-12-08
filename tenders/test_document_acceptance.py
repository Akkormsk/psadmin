from decimal import Decimal

from django.test import TestCase, TransactionTestCase

from tender_selection.services import decide_document_proposals
from . import test_document_components as fixtures
from .calculation_v2_pipeline import build_commercial_items
from .document_enrichment import notification_quote_source
from .models import TenderCommercialItem, TenderComputeJob, TenderComputeLine, TenderEstimate, TenderLine


class DocumentAcceptanceSmokeTests(TestCase):
    setUp = fixtures.DocumentComponentAcceptanceTests.setUp
    row = fixtures.DocumentComponentAcceptanceTests.row
    stage = fixtures.DocumentComponentAcceptanceTests.stage

    def test_accept_refreshes_same_working_good_without_rewriting_old_estimate(self):
        parent = self.parents[0]
        good = build_commercial_items(tender=self.tender, sources=[parent])[0]
        component = good.components.get()
        estimate = TenderEstimate.objects.create(owner=self.admin, tender=self.tender, tender_number='saved', name='Прежний расчёт')
        line = TenderLine.objects.create(estimate=estimate, commercial_item=good, name='Прежнее описание', quantity=100,
            nmck_unit=1000, requirements={'characteristics': [{'name': 'Цвет', 'value': 'красный'}]})
        proposal = self.stage([self.row(parent, relationship='enrich', quantity=100, name='Уточнённый товар')])['created'][0]
        # Speculative routes must not alter the accepted good before review.
        self.assertEqual(build_commercial_items(tender=self.tender, sources=[proposal]), [])
        self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 1)
        good.refresh_from_db()
        self.assertEqual(good.display_name, parent.original_text)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        good.refresh_from_db()
        self.assertEqual(good.display_name, proposal.original_text)
        self.assertEqual(good.components.get(status='active').pk, component.pk)
        self.assertEqual(list(good.source_items.values_list('pk', flat=True)), [proposal.pk])
        self.assertEqual(TenderCommercialItem.objects.filter(tender=self.tender).count(), 1)
        proposal.refresh_from_db()
        self.assertEqual(build_commercial_items(tender=self.tender, sources=[proposal])[0].pk, good.pk)
        self.assertEqual(good.components.get(status='active').pk, component.pk)
        line.refresh_from_db()
        self.assertEqual(line.name, 'Прежнее описание')
        self.assertEqual(line.requirements['characteristics'][0]['value'], 'красный')

    def test_kit_parts_keep_totals_and_do_not_inherit_whole_kit_price(self):
        parent = self.parents[0]
        old = build_commercial_items(tender=self.tender, sources=[parent])[0]
        result = self.stage([self.row(parent, name='Ручка', per_parent='2'), self.row(parent, name='Блокнот', per_parent='3')])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        old.refresh_from_db()
        self.assertEqual(old.status, 'superseded')
        goods = list(TenderCommercialItem.objects.filter(tender=self.tender, status='active'))
        self.assertEqual({good.quantity for good in goods}, {Decimal('200'), Decimal('300')})
        for good in goods:
            self.assertEqual(good.components.get().effective_quantity, good.quantity)
        for source in result['created']:
            self.assertIsNone(notification_quote_source(source))
        self.assertEqual(self.tender.notification_raw, self.payload)

    def test_completeness_stays_with_one_finished_product(self):
        parent = self.parents[0]
        proposal = self.stage([self.row(parent, relationship='enrich', quantity=100, supply_kind='finished',
            requirements={'characteristics': [{'name': 'Комплектация', 'value': 'чехол и инструкция', 'scope': 'completeness'}]})])['created'][0]
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        good = TenderCommercialItem.objects.get(tender=self.tender, status='active')
        self.assertEqual(good.components.count(), 1)
        self.assertTrue(any(fact.get('scope') == 'completeness' for fact in good.requirements['characteristics']))
        self.assertEqual(good.quantity, proposal.quantity)

    def test_reject_retains_evidence_already_used_by_proposed_route(self):
        parent = self.parents[0]
        proposal = self.stage([self.row(parent)])["created"][0]
        draft = build_commercial_items(tender=self.tender, sources=[proposal])[0]
        job = TenderComputeJob.objects.create(tender=self.tender, status='ready')
        TenderComputeLine.objects.create(job=job, source_item=proposal, commercial_item=draft)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'reject', schedule_routes=False)
        proposal.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(proposal.source_type, 'document_rejected')
        self.assertEqual(draft.status, 'rejected')
        parent.refresh_from_db()
        self.assertTrue(parent.is_active)

    def test_partial_document_addition_keeps_unmentioned_notice_facts(self):
        parent = self.parents[0]
        parent.requirements = {'characteristics': [{'name': 'Материал', 'value': 'металл'}, {'name': 'Цвет', 'value': 'синий'}]}
        parent.save(update_fields=['requirements'])
        result = self.stage([self.row(parent, relationship='enrich', quantity=100, requirements={'reconciled': True,
            'characteristics': [{'name': 'Упаковка', 'value': 'индивидуальная', 'resolution': 'new', 'baseline_refs': []}]})])
        self.assertEqual(result['state'], 'needs_review')
        proposal = result['created'][0]
        self.assertEqual({fact['name'] for fact in proposal.requirements['characteristics']}, {'Материал', 'Цвет', 'Упаковка'})


class DocumentRepeatSmokeTests(DocumentAcceptanceSmokeTests):
    """Repeat the accepted kit through the real shared writer; never call paid APIs."""
    def test_badge_wording_does_not_create_another_notice_position(self):
        from unittest.mock import patch
        from tender_selection.national_regime import LABELS
        from .calculation_v2_pipeline import ingest_source_items
        before = [row.pk for row in self.parents]
        with patch.dict(LABELS, {'unknown': ('gray', 'Сведения не указаны', 'Изменён только текст бейджа')}):
            self.assertEqual([row.pk for row in ingest_source_items(self.tender)], before)
        self.assertEqual(self.tender.v2_source_items.count(), len(before))

    def test_identical_accepted_composition_does_not_request_another_decision(self):
        parent = self.parents[0]
        row = self.row(parent)
        self.stage([row])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        accepted = parent.derived_items.get(is_active=True)
        row['accepted_source_item_id'] = accepted.pk
        result = self.stage([row])
        self.assertEqual(result['state'], 'no_change')
        self.assertFalse(result['created'])
        accepted.refresh_from_db()
        self.assertTrue(accepted.is_active)
        self.assertEqual(accepted.source_type, 'document_extraction')

    def test_one_changed_part_keeps_unchanged_siblings_and_does_not_highlight_same_quantity(self):
        from .document_enrichment import document_proposal_changes
        parent = self.parents[0]
        rows = [self.row(parent, name='Изделие А'), self.row(parent, name='Изделие Б')]
        self.stage(rows)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        for row, accepted in zip(rows, parent.derived_items.filter(is_active=True).order_by('pk')):
            row['accepted_source_item_id'] = accepted.pk
        rows[0]['requirements'] = {'characteristics': [{'name': 'Цвет', 'value': 'Красный'}]}
        result = self.stage(rows)
        self.assertEqual(len(result['created']), len(rows))
        for proposal in result['created']:
            changes = document_proposal_changes(proposal)
            self.assertFalse(changes['quantity'])
            self.assertFalse(changes['unit'])
        self.assertEqual([len(document_proposal_changes(row)['rows']) for row in result['created']], [1, 0])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        self.assertEqual(parent.derived_items.filter(is_active=True).count(), len(rows))

    def _duplicate_accepted_group(self, *, changed=False):
        from copy import deepcopy
        from .models import TenderSourceItem
        parent = self.parents[0]
        self.stage([self.row(parent)])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        source = parent.derived_items.get(is_active=True)
        duplicate_root = TenderSourceItem.objects.create(tender=self.tender, source_key=parent.source_key + ':v:old-label',
            source_type='notification', original_text=parent.original_text, quantity=parent.quantity, unit=parent.unit,
            requirements=deepcopy(parent.requirements), metadata=deepcopy(parent.metadata), is_active=False)
        duplicate = TenderSourceItem.objects.create(tender=self.tender, source_key='duplicate-evidence', parent=duplicate_root,
            source_type='document_extraction', original_text=source.original_text, quantity=source.quantity, unit=source.unit,
            requirements={'characteristics': [{'name': 'Цвет', 'value': 'Другой'}]} if changed else deepcopy(source.requirements),
            metadata=deepcopy(source.metadata), is_active=True)
        good = build_commercial_items(tender=self.tender, sources=[duplicate])[0]
        return source, duplicate, good

    def test_equal_duplicates_retire_without_deleting_goods_or_saved_estimate(self):
        from .tender_data import reconcile_duplicate_notice_items
        source, duplicate, good = self._duplicate_accepted_group()
        previous_good = source.commercial_items.get()
        estimate = TenderEstimate.objects.create(owner=self.admin, tender=self.tender, name='Сохранённый расчёт')
        line = TenderLine.objects.create(estimate=estimate, commercial_item=previous_good, name='Прежний товар', quantity=200, nmck_unit=100)
        preview = reconcile_duplicate_notice_items(self.tender)
        source.refresh_from_db()
        self.assertTrue(source.is_active)
        self.assertEqual(preview['source_aliases'], {source.pk: duplicate.pk})
        self.assertEqual(reconcile_duplicate_notice_items(self.tender, apply=True), preview)
        source.refresh_from_db(); previous_good.refresh_from_db(); good.refresh_from_db(); line.refresh_from_db()
        self.assertFalse(source.is_active)
        self.assertEqual(previous_good.status, 'superseded')
        self.assertEqual(good.status, 'active')
        self.assertEqual(line.commercial_item_id, previous_good.pk)
        self.assertEqual(line.nmck_unit, 100)
        self.assertFalse(reconcile_duplicate_notice_items(self.tender, apply=True)['source_aliases'])

    def test_different_accepted_requirements_are_not_merged_by_name(self):
        from .tender_data import reconcile_duplicate_notice_items
        source, duplicate, good = self._duplicate_accepted_group(changed=True)
        plan = reconcile_duplicate_notice_items(self.tender, apply=True)
        self.assertTrue(plan['conflicting_groups'])
        self.assertFalse(plan['source_aliases'])
        source.refresh_from_db(); duplicate.refresh_from_db()
        self.assertTrue(source.is_active)
        self.assertTrue(duplicate.is_active)


    def test_explicit_identity_survives_renaming_and_preserves_draft_boundary(self):
        from .document_enrichment import document_proposal_changes
        parent = self.parents[0]
        self.stage([self.row(parent, name='Изготовление изделия по техническому заданию')])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        accepted = parent.derived_items.get(is_active=True)
        current = accepted.commercial_items.get(status='active')
        row = self.row(parent, name='Изделие', accepted_source_item_id=accepted.pk)
        proposal = self.stage([row])['created'][0]
        changes = document_proposal_changes(proposal)
        self.assertTrue(changes['name'])
        self.assertFalse(changes['quantity'])
        self.assertFalse(changes['unit'])
        self.assertFalse(changes['removed'])
        self.assertEqual(build_commercial_items(tender=self.tender, sources=[proposal]), [])
        current.refresh_from_db()
        self.assertEqual(current.status, 'active')
        self.assertEqual(list(current.source_items.values_list('pk', flat=True)), [accepted.pk])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        current.refresh_from_db()
        self.assertEqual(current.display_name, 'Изделие')
        self.assertEqual(current.status, 'active')
        self.assertEqual(list(current.source_items.values_list('pk', flat=True)), [proposal.pk])

    def test_real_quantity_change_compares_to_accepted_part_not_aggregate(self):
        from .document_enrichment import document_proposal_changes
        parent = self.parents[0]
        self.stage([self.row(parent)])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        accepted = parent.derived_items.get(is_active=True)
        proposal = self.stage([self.row(parent, per_parent='0.5', name='Уточнённое изделие',
                                       accepted_source_item_id=accepted.pk)])['created'][0]
        changes = document_proposal_changes(proposal)
        self.assertTrue(changes['quantity'])
        self.assertFalse(changes['unit'])
        self.assertEqual(proposal.quantity, parent.quantity * Decimal('0.5'))

    def test_another_groups_identity_is_rejected_without_staging(self):
        parent = self.parents[0]
        before = self.tender.v2_source_items.count()
        result = self.stage([self.row(parent, accepted_source_item_id=self.parents[1].pk)])
        self.assertEqual(result['state'], 'validation_failure')
        self.assertFalse(result['created'])
        self.assertEqual(self.tender.v2_source_items.count(), before)

    def test_staged_accepted_specification_survives_an_empty_model_addition(self):
        from unittest.mock import patch
        from .calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality
        parent = self.parents[0]
        self.stage([self.row(parent)])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        accepted = parent.derived_items.get(is_active=True)
        engine = GatewayDocumentEnricher()
        with patch('tender_selection.services.documents_html'):
            engine.prepare_stages(self.tender, [parent], assess_quality(self.tender, [parent])['documents'])
        good = {'key': 'accepted-part', 'source_id': parent.pk, 'accepted_source_item_id': accepted.pk,
                'kind': 'kit', 'name': 'Изделие', 'provenance': {}}
        result = engine.reconcile_specifications([{'key': good['key'], 'characteristics': []}], [good])
        self.assertFalse(engine.specification_gaps)
        self.assertEqual([(fact['name'], fact['value']) for fact in result[good['key']]['characteristics']],
                         [(fact['name'], fact['value']) for fact in accepted.requirements['characteristics']])
        self.assertIn('accepted_items', engine.working_context[parent.pk])


    def test_cached_accepted_source_ids_resolve_to_current_goods_after_acceptance(self):
        from copy import deepcopy
        from unittest.mock import patch
        from .calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality, enrich_suspicious_tender
        from .models import TenderSourceItem, CalculationComponent
        parent = self.parents[0]
        rows = [self.row(parent, name='Изделие А'), self.row(parent, name='Изделие Б')]
        self.stage(rows)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        originals = list(parent.derived_items.filter(is_active=True).order_by('pk'))
        original_ids = {row.original_text: row.pk for row in originals}
        working_ids = {row.original_text: row.commercial_items.get(status='active').pk for row in originals}
        revised = [self.row(parent, name=row.original_text, accepted_source_item_id=row.pk,
                   requirements={'characteristics': [{'name': 'Цвет', 'value': 'Синий'}, {'name': 'Материал', 'value': 'Бумага'}]})
                   for row in originals]
        self.stage(revised)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        current = {row.original_text: row for row in parent.derived_items.filter(is_active=True)}
        self.assertEqual(set(current), set(original_ids))
        self.assertTrue(all(current[name].pk != old_id for name, old_id in original_ids.items()))
        self.assertEqual({name: row.commercial_items.get(status='active').pk for name, row in current.items()}, working_ids)
        before = list(CalculationComponent.objects.filter(commercial_item__tender=self.tender).values_list('pk','commercial_item_id','source_item_id'))
        engine = GatewayDocumentEnricher()
        with patch('tender_selection.services.documents_html'):
            engine.prepare_stages(self.tender, [parent], assess_quality(self.tender, [parent])['documents'])
        reply = [{'source_id': parent.pk, 'kind': 'kit', 'name': parent.original_text,
                  'reason': 'Подтверждённый состав', 'goods': [
                      {'name': name, 'accepted_source_item_id': old_id, 'is_new_product': False,
                       'quantity_per_parent': 2, 'unit': 'шт'} for name, old_id in original_ids.items()]}]
        saved = deepcopy(reply)
        with patch.object(engine, 'stage_quote', return_value={'document_url': 'https://zakupki.gov.ru/components'}), patch('tenders.services._ai_gateway_json', side_effect=AssertionError('AI forbidden')):
            goods = engine.reconcile_structure(reply)
            self.assertFalse(engine.validation_gaps)
            self.assertEqual({g['name']: g['accepted_source_item_id'] for g in goods}, {name: row.pk for name, row in current.items()})
            self.assertEqual(reply, saved)
            engine.prepared_entries(goods)
            result = enrich_suspicious_tender(self.tender, assess_quality(self.tender, [parent]), engine)
            self.assertEqual(result['state'], 'no_change')
            self.assertFalse(result['created'])
            duplicate = deepcopy(reply)
            duplicate[0]['goods'][1]['accepted_source_item_id'] = current[goods[0]['name']].pk
            retained = engine.reconcile_structure(duplicate)
            self.assertTrue(engine.validation_gaps)
            self.assertEqual({g['accepted_source_item_id'] for g in retained}, {row.pk for row in current.values()})
            self.assertTrue(all(g['kind'] == 'kit' and g['retained_composition'] for g in retained))
            engine.prepared_entries(retained)
            result = enrich_suspicious_tender(self.tender, assess_quality(self.tender, [parent]), engine)
            self.assertEqual(result['state'], 'no_change')
            self.assertFalse(result['created'])
        self.assertEqual(list(CalculationComponent.objects.filter(commercial_item__tender=self.tender).values_list('pk','commercial_item_id','source_item_id')), before)

    def test_completed_no_change_retires_old_proposal_without_touching_accepted_good(self):
        from tender_selection.services import _save_intake_proposals
        from .models import TenderSourceItem
        parent = self.parents[0]
        self.stage([self.row(parent)])
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        accepted = parent.derived_items.get(is_active=True)
        old = TenderSourceItem.objects.create(tender=self.tender, parent=parent, source_key='legacy-review',
            source_type='document_proposal', original_text='Устаревшая формулировка', is_active=False)
        job = TenderComputeJob.objects.create(tender=self.tender, version='v2-intake-refresh')
        _save_intake_proposals(job, {'created': [], 'state': 'no_change'}, incomplete=False)
        accepted.refresh_from_db(); old.refresh_from_db()
        self.assertTrue(accepted.is_active)
        self.assertEqual(old.source_type, 'document_superseded')


class AcceptedRoutingFlowTests(TransactionTestCase):
    setUp = fixtures.DocumentComponentAcceptanceTests.setUp
    row = fixtures.DocumentComponentAcceptanceTests.row
    stage = fixtures.DocumentComponentAcceptanceTests.stage

    def router(self):
        from unittest.mock import Mock
        from .models import ProcessDefinition
        from .calculation_v2_pipeline import RouteDecision
        process = ProcessDefinition.objects.create(name='Исполнение')
        router = Mock(cost_rub=0, diagnostics={})
        router.route.side_effect = lambda **kw: [RouteDecision(item.pk, (process.pk,), Decimal('.9'), {}) for item in kw['items']]
        return router

    def run_routes(self, router):
        from tender_selection.services import _run_document_analysis
        job = TenderComputeJob.objects.create(tender=self.tender, version='v2-intake-refresh',
            status='queued', diagnostics={'routes_only': True})
        _run_document_analysis(job.pk, router=router)
        job.refresh_from_db()
        return job

    def test_pending_tz_routes_before_acceptance_then_reuses(self):
        from unittest.mock import patch
        from django.urls import reverse
        from .models import ComponentRoutePlan
        proposal = self.stage([self.row(self.parents[0])])['created'][0]
        router = self.router()
        waiting = self.run_routes(router)
        router.route.assert_called_once()
        self.assertEqual(waiting.status, 'needs_review')
        self.assertEqual(waiting.diagnostics['stages']['routing']['state'], 'complete')
        self.assertTrue(TenderCommercialItem.objects.filter(source_items=proposal, status='draft').exists())
        response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]), {'analysis_snapshot': '1', 'full_card': '1'})
        self.assertNotContains(response, f'data-route-source="{proposal.pk}"')
        with patch('tender_selection.services.refresh_document_analysis') as scheduled:
            decide_document_proposals(self.admin, self.tender.pk, self.parents[0].pk, 'accept')
        scheduled.assert_called_once_with(self.admin, self.tender.pk, routes_only=True)
        first = self.run_routes(router)
        self.assertEqual(first.status, 'ready')
        plans = list(ComponentRoutePlan.objects.values_list('pk', flat=True))
        second = self.run_routes(router)
        self.assertEqual(second.status, 'ready')
        self.assertEqual(router.route.call_count, 1)
        self.assertEqual(list(ComponentRoutePlan.objects.values_list('pk', flat=True)), plans)
        self.assertFalse(self.tender.estimates.exists())

    def test_full_refresh_builds_draft_routes_before_review(self):
        from unittest.mock import Mock, patch
        from tender_selection.services import _run_document_analysis
        proposal = self.stage([self.row(self.parents[0])])['created'][0]
        router = self.router()
        job = TenderComputeJob.objects.create(tender=self.tender, version='v2-intake-refresh',
            trigger='manual_document_refresh', status='queued', diagnostics={})
        with patch('tender_selection.services.notification_for', return_value=self.tender.notification_raw), patch('tender_selection.services.extras_for'), patch('tender_selection.services._refresh_intake_profile'), patch('tenders.calculation_v2_pipeline.enrich_suspicious_tender', return_value={'created': [proposal], 'state': 'needs_review', 'diagnostics': []}):
            _run_document_analysis(job.pk, enricher=Mock(cost_rub=0, diagnostics={}), router=router)
        job.refresh_from_db()
        self.assertEqual(job.status, 'needs_review')
        self.assertEqual(job.diagnostics['stages']['routing']['state'], 'complete')
        router.route.assert_called_once()
        self.assertTrue(TenderCommercialItem.objects.filter(source_items=proposal, status='draft').exists())

    def test_existing_goods_are_not_duplicated_to_prepare_unaccepted_revisions(self):
        from .calculation_v2_pipeline import source_route_snapshots
        router = self.router()
        self.run_routes(router)
        original = source_route_snapshots(self.tender)
        parent = self.parents[0]
        good = TenderCommercialItem.objects.get(source_items=parent, status='active')
        proposal = self.stage([self.row(parent, relationship='enrich', quantity=parent.quantity,
            name='Уточнённый товар')])['created'][0]
        self.run_routes(router)
        current = source_route_snapshots(self.tender)
        self.assertEqual({key: (row['plan_id'], row['steps'], row['state']) for key, row in current.items()},
            {key: (row['plan_id'], row['steps'], row['state']) for key, row in original.items()})
        self.assertEqual(router.route.call_count, 1)
        self.assertFalse(TenderCommercialItem.objects.filter(source_items=proposal, status='draft').exists())
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        good.refresh_from_db()
        self.assertEqual(good.status, 'active')
        self.assertEqual(list(good.source_items.values_list('pk', flat=True)), [proposal.pk])
        self.run_routes(router)
        self.assertEqual(router.route.call_count, 2)
        route = source_route_snapshots(self.tender)[proposal.pk]
        self.assertEqual(route['state'], 'ready')
        self.assertEqual(route['plan_id'], original[parent.pk]['plan_id'])
        self.assertEqual([step['id'] for step in route['steps']], [step['id'] for step in original[parent.pk]['steps']])

    def test_reject_keeps_accepted_route_and_does_not_call_router_again(self):
        from .calculation_v2_pipeline import source_route_snapshots
        router = self.router()
        self.run_routes(router)
        original = source_route_snapshots(self.tender)
        parent = self.parents[0]
        proposal = self.stage([self.row(parent, relationship='enrich', quantity=parent.quantity,
            name='Уточнённый товар')])['created'][0]
        self.run_routes(router)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'reject', schedule_routes=False)
        self.run_routes(router)
        self.assertEqual(router.route.call_count, 1)
        self.assertEqual(source_route_snapshots(self.tender), original)
        self.assertFalse(TenderCommercialItem.objects.filter(source_items=proposal).exists())

    def test_edit_rebuilds_only_changed_proposal_route(self):
        router = self.router()
        proposals = self.stage([self.row(parent) for parent in self.parents])['created']
        self.run_routes(router)
        proposal = proposals[0]
        proposal.original_text = 'Изделие после корректировки'
        proposal.save(update_fields=['original_text'])
        self.run_routes(router)
        self.assertEqual(router.route.call_count, 2)
        self.assertEqual([item.source_item_id for item in router.route.call_args.kwargs['items']], [proposal.pk])
        for parent in self.parents:
            decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        self.run_routes(router)
        self.assertEqual(router.route.call_count, 2)

    def test_legacy_route_for_exact_proposal_survives_promotion(self):
        from .models import ComponentRoutePlan, ComponentOperationStep
        from .calculation_v2_pipeline import source_route_fingerprint, _knowledge_for, source_route_snapshots
        proposal = self.stage([self.row(self.parents[0])])['created'][0]
        draft = build_commercial_items(tender=self.tender, sources=[proposal])[0]
        router = self.router()
        from .models import ProcessDefinition
        processes = list(ProcessDefinition.objects.filter(is_active=True).order_by('pk'))
        plan = ComponentRoutePlan.objects.create(commercial_item=draft, component=draft.components.get(),
            status='ready', metadata={'input_fingerprint': source_route_fingerprint(proposal, processes, _knowledge_for([])), 'confidence': '.9'})
        step = ComponentOperationStep.objects.create(route_plan=plan, process=processes[0], position=1)
        decide_document_proposals(self.admin, self.tender.pk, self.parents[0].pk, 'accept', schedule_routes=False)
        plan.refresh_from_db()
        self.assertEqual(plan.status, 'ready')
        self.assertEqual(source_route_snapshots(self.tender)[proposal.pk]['state'], 'ready')
        self.run_routes(router)
        routed_ids = [item.source_item_id for item in router.route.call_args.kwargs['items']]
        self.assertNotIn(proposal.pk, routed_ids)
        self.assertEqual(plan.steps.get().pk, step.pk)

class AcceptedSourceLineageReplayTests(TestCase):
    setUp = fixtures.DocumentComponentAcceptanceTests.setUp
    row = fixtures.DocumentComponentAcceptanceTests.row
    stage = fixtures.DocumentComponentAcceptanceTests.stage

    def test_saved_structure_references_resolve_after_accepted_kit_revision(self):
        from copy import deepcopy
        from unittest.mock import patch
        from .calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality, enrich_suspicious_tender

        parent = self.parents[0]
        rows = [self.row(parent, name='Первое изделие'), self.row(parent, name='Второе изделие')]
        self.stage(rows)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        old = list(parent.derived_items.filter(is_active=True).order_by('pk'))
        original = {item.pk: (item.commercial_items.get(status='active').pk,
                    item.commercial_items.get(status='active').components.get().pk) for item in old}
        cached = [{'source_id': parent.pk, 'kind': 'kit', 'name': parent.original_text,
                   'reason': 'Документ перечисляет самостоятельные изделия',
                   'evidence': [{'doc_id': 1, 'quote': 'В позиции А два изделия', 'section': 'Таблица'}],
                   'goods': [{'accepted_source_item_id': item.pk, 'is_new_product': False,
                              'name': item.original_text, 'quantity_per_parent': item.metadata['quantity_per_parent'],
                              'unit': item.unit} for item in reversed(old)]}]
        saved = deepcopy(cached)
        for row, item in zip(rows, old):
            row['accepted_source_item_id'] = item.pk
        rows[0]['requirements'] = {'characteristics': [{'name': 'Цвет', 'value': 'Синий'},
                                                        {'name': 'Размер', 'value': 'А5'}]}
        self.stage(rows)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        current = {item.supersedes_id: item for item in parent.derived_items.filter(is_active=True)}
        self.assertEqual(set(current), set(original))
        engine = GatewayDocumentEnricher()
        with patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=AssertionError('paid call forbidden')):
            quality = assess_quality(self.tender, [parent])
            engine.prepare_stages(self.tender, [parent], quality['documents'])
            goods = engine.reconcile_structure(cached)
            self.assertFalse(engine.validation_gaps)
            self.assertEqual([good['accepted_source_item_id'] for good in goods],
                             [current[item.pk].pk for item in reversed(old)])
            specs = engine.reconcile_specifications([{'key': good['key'], 'characteristics': []} for good in goods], goods)
            engine.prepared_entries(goods, specifications=specs)
            result = enrich_suspicious_tender(self.tender, quality, engine)
        self.assertEqual(cached, saved)
        self.assertEqual(result['state'], 'no_change')
        self.assertFalse(result['created'])
        self.assertEqual({old_id: (item.commercial_items.get(status='active').pk,
                          item.commercial_items.get(status='active').components.get().pk)
                          for old_id, item in current.items()}, original)

    def test_historical_aliases_refuse_competing_successors_and_other_parent(self):
        from .models import TenderSourceItem
        from .calculation_v2_pipeline import accepted_document_source_aliases
        parent, other = self.parents
        def evidence(key, group, *, active, previous=None):
            return TenderSourceItem.objects.create(
                tender=self.tender, source_key=key, source_type='document_extraction',
                parent=group, supersedes=previous, is_active=active, original_text=key,
                quantity=1, metadata={'relationship': 'component'})
        old = evidence('old-accepted', parent, active=False)
        first = evidence('first-current', parent, active=True, previous=old)
        second = evidence('second-current', parent, active=True, previous=old)
        wrong_parent = evidence('wrong-parent', other, active=True, previous=old)
        self.assertNotIn(old.pk, accepted_document_source_aliases(self.tender, {first.pk:first, second.pk:second}))
        self.assertNotIn(old.pk, accepted_document_source_aliases(self.tender, {wrong_parent.pk:wrong_parent}))
        second.is_active = False
        second.save(update_fields=['is_active'])
        self.assertEqual(accepted_document_source_aliases(self.tender, {first.pk:first})[old.pk].pk, first.pk)

    def test_canonical_structure_identity_survives_evidence_revision(self):
        from copy import deepcopy
        from unittest.mock import patch
        from .calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality
        parent, other = self.parents
        rows = [self.row(parent, name='Первое изделие'), self.row(parent, name='Второе изделие')]
        self.stage(rows)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        old = list(parent.derived_items.filter(is_active=True).order_by('pk'))
        self.assertEqual(len(old), 2)
        expected = {}
        for item in old:
            good = item.commercial_items.get(status='active')
            expected[item.pk] = (good.pk, good.components.get().pk)

        def engine_for():
            engine = GatewayDocumentEnricher()
            with patch('tender_selection.services.documents_html'), patch('tenders.services._ai_gateway_json', side_effect=AssertionError('paid call forbidden')):
                engine.prepare_stages(self.tender, [parent, other], assess_quality(self.tender, [parent, other])['documents'])
            return engine

        first = engine_for()
        accepted = first.working_context[parent.pk]['accepted_items']
        self.assertEqual({item['accepted_source_item_id']: (item.get('commercial_item_id'), item.get('component_id')) for item in accepted}, expected)
        reply = {'source_id': parent.pk, 'kind': 'kit', 'name': parent.original_text,
                 'reason': 'Самостоятельные изделия',
                 'evidence': [{'doc_id': 1, 'quote': 'В позиции А два изделия'}],
                 'goods': [{'commercial_item_id': expected[item.pk][0], 'component_id': expected[item.pk][1],
                            'name': item.original_text, 'quantity_per_parent': item.metadata['quantity_per_parent'],
                            'unit': item.unit} for item in reversed(old)]}
        saved = deepcopy(reply)
        for row, item in zip(rows, old):
            row['accepted_source_item_id'] = item.pk
        rows[0]['requirements'] = {'characteristics': [{'name': 'Цвет', 'value': 'Синий'}, {'name': 'Размер', 'value': 'А5'}]}
        self.stage(rows)
        decide_document_proposals(self.admin, self.tender.pk, parent.pk, 'accept', schedule_routes=False)
        current = {item.supersedes_id: item for item in parent.derived_items.filter(is_active=True)}
        self.assertEqual(set(current), set(expected))
        engine = engine_for()
        engine.stage_sources = {parent.pk: parent}
        goods = engine.validate_structure([reply])
        self.assertEqual([(g['commercial_item_id'], g['component_id']) for g in goods], [expected[item.pk] for item in reversed(old)])
        self.assertEqual([g['accepted_source_item_id'] for g in goods], [current[item.pk].pk for item in reversed(old)])
        self.assertEqual(reply, saved)
        # Neither crossed IDs, a conflicting historical reference, nor a different parent can redirect the goods.
        crossed = deepcopy(reply)
        crossed['goods'][0]['component_id'] = crossed['goods'][1]['component_id']
        with self.assertRaisesRegex(ValueError, 'постоянным ID'):
            engine.validate_structure([crossed])
        conflict = deepcopy(reply)
        conflict['goods'][0]['accepted_source_item_id'] = old[0].pk
        with self.assertRaisesRegex(ValueError, 'постоянным ID'):
            engine.validate_structure([conflict])
        foreign = deepcopy(reply)
        foreign['source_id'] = other.pk
        engine.stage_sources = {other.pk: other}
        with self.assertRaisesRegex(ValueError, 'ранее принятым товаром'):
            engine.validate_structure([foreign])
