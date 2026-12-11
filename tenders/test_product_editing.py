from copy import deepcopy
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from tender_selection.models import Tender
from .models import ComponentRoutePlan, TenderCommercialItem, TenderLine, TenderSourceItem
from .calculation_v2_pipeline import ingest_source_items, build_commercial_items
from .test_calculation_v2_pipeline import notification, raw_item
from .product_editing import product_editor, save_products


class ProductEditingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('editor', password='test')
        self.tender = Tender.objects.create(purchase_number='edit-test', title='Поставка', notification_raw=notification([raw_item('Сумка', '100')], []))
        ingest_source_items(self.tender)
        self.good = build_commercial_items(tender=self.tender)[0]
        self.source = self.good.source_items.get()

    def save(self, state):
        return save_products(self.user, self.tender.pk, state)

    def test_edit_manual_price_preserves_sources_and_updates_one_working_estimate(self):
        original = deepcopy(self.tender.notification_raw)
        state = product_editor(self.tender)
        row = state['items'][0]
        row.update(name='Сумка с печатью', quantity='200', mode='manual', cost_entry='parts', material='50', application='10', logistics='0')
        self.save(state)
        self.good.refresh_from_db()
        self.source.refresh_from_db()
        self.tender.refresh_from_db()
        self.assertEqual(self.good.quantity, 200)
        self.assertEqual(self.source.quantity, 100)
        self.assertEqual(self.tender.notification_raw, original)
        estimate = self.tender.estimates.latest('pk')
        self.assertEqual(estimate.lines.get().material_unit, 50)
        self.assertEqual(estimate.lines.get().commercial_item_id, self.good.pk)
        state = product_editor(self.tender)
        state['items'][0]['material'] = '70'
        self.save(state)
        self.assertEqual(self.tender.estimates.count(), 1)
        self.assertEqual(self.tender.estimates.latest('pk').pk, estimate.pk)
        self.assertEqual(estimate.lines.get().material_unit, 70)
        self.assertIsNone(estimate.supersedes_id)

    def test_read_cancel_and_conflict_do_not_write(self):
        state = product_editor(self.tender)
        state['items'][0]['name'] = 'Черновик'
        self.assertEqual(product_editor(self.tender)['items'][0]['name'], 'Сумка')
        self.save(state)
        with self.assertRaisesMessage(ValueError, 'изменились'):
            self.save(state)

    def test_add_exclude_and_keep_route_history(self):
        self.save(product_editor(self.tender))
        old_line = self.tender.estimates.get().lines.get()
        component = self.good.components.get()
        plan = ComponentRoutePlan.objects.create(commercial_item=self.good, component=component)
        state = product_editor(self.tender)
        state['items'] = [dict(key='new-item', name='Коробка', quantity='2', unit='шт', mode='manual', cost_entry='parts', material='0', application='0', logistics='0', nmck='100', components=[])]
        self.save(state)
        self.good.refresh_from_db()
        self.assertEqual(self.good.status, 'excluded')
        old_line.refresh_from_db()
        self.assertFalse(old_line.is_active)
        self.assertEqual(old_line.commercial_item_id, self.good.pk)
        self.assertTrue(ComponentRoutePlan.objects.filter(pk=plan.pk).exists())
        self.assertEqual(product_editor(self.tender)['items'][0]['name'], 'Коробка')
        build_commercial_items(tender=self.tender)
        self.good.refresh_from_db()
        self.assertEqual(self.good.status, 'excluded')

    def test_component_edit_and_manual_mode_roundtrip(self):
        state = product_editor(self.tender)
        state['items'][0]['components'] = [dict(key='new-component', name='Лента', quantity='2', unit='шт', mode='manual', cost_entry='parts', material='3', application='0', logistics='0', nmck='')]
        self.save(state)
        self.good.refresh_from_db()
        self.assertEqual(self.good.structure, TenderCommercialItem.Structure.COMPOSITE)
        component = self.good.components.get(status='active')
        self.assertEqual(component.effective_quantity, Decimal('200'))
        estimate = self.tender.estimates.latest('pk')
        self.assertEqual(estimate.lines.get().component_id, component.pk)
        self.client.force_login(self.user)
        from django.urls import reverse
        response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]),
                                   {'analysis_snapshot': '1', 'full_card': '1'}, secure=True)
        self.assertEqual(response.context['display_items'][0]['finance']['purchase_total'], Decimal('600'))
        state = product_editor(self.tender)
        row = state['items'][0]
        row.update(mode='manual', cost_entry='parts', material='12', application='0', logistics='0')
        self.save(state)
        state = product_editor(self.tender)
        state['items'][0]['mode'] = 'route'
        self.save(state)
        self.assertEqual(product_editor(self.tender)['items'][0]['material'], '12')

    def test_invalid_and_foreign_rows_rollback(self):
        state = product_editor(self.tender)
        state['items'][0]['quantity'] = 'NaN'
        with self.assertRaises(ValueError):
            self.save(state)
        self.assertFalse(self.tender.estimates.exists())
        state = product_editor(self.tender)
        state['items'][0]['key'] = 'good-99999'
        with self.assertRaises(ValueError):
            self.save(state)

    def test_real_card_and_save_endpoint_share_working_quantity_and_finances(self):
        from django.urls import reverse
        from unittest.mock import patch
        self.client.force_login(self.user)
        state = product_editor(self.tender)
        state['items'][0].update(quantity='200')
        state['confirmations'] = {'quantity': [state['items'][0]['key']], 'nmck': [], 'exclusions': []}
        response = self.client.post(reverse('tender_selection:save_products', args=[self.tender.pk]), state, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        with patch('tender_selection.views.notification_for', side_effect=AssertionError('Unexpected source request')):
            response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]), {'analysis_snapshot': '1', 'full_card': '1'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-product-edit')
        self.assertEqual(response.context['display_items'][0]['quantity'], 200)
        self.assertIsNone(response.context['display_items'][0]['finance']['purchase_total'])
        self.assertIsNone(response.context['product_finance_totals']['purchase_total'])
        self.assertEqual(response.context['product_calculation']['input_status']['state'], 'current')

    def test_notice_only_rows_are_connected_to_the_editor(self):
        from django.urls import reverse
        tender = Tender.objects.create(purchase_number='notice-ui', title='Извещение', notification_raw=notification([raw_item('Блокнот', '10')], []))
        self.client.force_login(self.user)
        response = self.client.get(reverse('tender_selection:detail', args=[tender.pk]), {'analysis_snapshot': '1', 'full_card': '1'}, secure=True)
        self.assertContains(response, 'data-product-edit-key="notice-0"')

    def test_editor_uses_cached_okei_units(self):
        state = product_editor(self.tender)
        self.assertIn({'code': '055', 'name': 'Квадратный метр', 'symbol': 'м^2'}, state['units'])

    def test_document_source_rows_use_the_matching_commercial_editor_key(self):
        from django.urls import reverse
        self.source.source_type = 'document_extraction'
        self.source.save(update_fields=['source_type'])
        self.client.force_login(self.user)
        response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]), {'analysis_snapshot': '1', 'full_card': '1'}, secure=True)
        self.assertContains(response, f'data-product-edit-key="good-{self.good.pk}"')

    def test_source_quantity_and_exclusion_need_explicit_confirmation(self):
        state = product_editor(self.tender)
        self.assertTrue(state['items'][0]['source_locked'])
        state['items'][0]['quantity'] = '200'
        with self.assertRaisesMessage(ValueError, 'Подтвердите изменение количества'):
            save_products(self.user, self.tender.pk, state, route_only=True)
        state = product_editor(self.tender)
        state['items'][0]['nmck'] = '999'
        with self.assertRaisesMessage(ValueError, 'Подтвердите изменение НМЦК'):
            save_products(self.user, self.tender.pk, state, route_only=True)
        state = product_editor(self.tender)
        key = state['items'][0]['key']
        state['items'] = []
        with self.assertRaisesMessage(ValueError, 'Подтвердите исключение'):
            save_products(self.user, self.tender.pk, state, route_only=True)
        state['confirmations'] = {'quantity': [], 'nmck': [], 'exclusions': [key]}
        save_products(self.user, self.tender.pk, state, route_only=True)
        self.good.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual(self.good.status, 'excluded')
        self.assertTrue(self.source.is_active)

    def test_route_reads_working_quantity_and_preserves_evidence(self):
        from .calculation_v2_pipeline import routing_source_items
        state = product_editor(self.tender)
        state['items'][0]['quantity'] = '200'
        self.save(state)
        self.assertEqual(routing_source_items(self.tender)[0].quantity, 200)
        self.source.refresh_from_db()
        self.assertEqual(self.source.quantity, 100)

    def test_missing_price_remains_unknown_and_explicit_zero_is_known(self):
        state = product_editor(self.tender)
        self.save(state)
        self.assertFalse(self.tender.estimates.latest('pk').lines.get().requirements['card_edit']['known'])
        state = product_editor(self.tender)
        state['items'][0].update(mode='manual', cost_entry='parts', material='0', nmck='0')
        self.save(state)
        self.assertTrue(self.tender.estimates.latest('pk').lines.get().requirements['card_edit']['known'])

    def test_saved_price_batch_does_not_depend_on_route_hash(self):
        from .product_editing import _route_price_matches_batch
        route = {"known": True, "basis": "old-hash", "price_quantity": "100", "price_unit": "шт",
                 "requirements": {"production": {"costs": [{"step_id": 1, "amount_total": "3000"}]}}}
        self.assertTrue(_route_price_matches_batch(route, Decimal("100"), "шт"))
        self.assertFalse(_route_price_matches_batch(route, Decimal("101"), "шт"))
        self.assertFalse(_route_price_matches_batch(route, Decimal("100"), "компл"))
        route["known"] = False
        self.assertFalse(_route_price_matches_batch(route, Decimal("100"), "шт"))

    def test_route_price_survives_rename_in_one_working_calculation(self):
        state = product_editor(self.tender)
        state['items'][0].update(mode='route', nmck='100')
        save_products(self.user, self.tender.pk, state, route_updates={
            f'good-{self.good.pk}': {'values': {'material': '30', 'application': '0', 'logistics': '0'},
                                     'known': True, 'requirements': {'production': {
                                         'stage': 'training_dialogue', 'route': {'processes': [{'id': 'goods'}]},
                                         'costs': [{'step_id': 'goods', 'amount_total': '3000'}]}}},
        })
        estimate = self.tender.estimates.get()
        self.assertTrue(estimate.lines.get().requirements['card_edit']['known'])
        state = product_editor(self.tender)
        state['items'][0]['name'] = 'Сумка уточнённая'
        self.save(state)
        estimate.refresh_from_db()
        line = estimate.lines.get()
        self.assertEqual(line.material_unit, Decimal('30'))
        self.assertTrue(line.requirements['card_edit']['known'])
        self.assertFalse(estimate.summary_snapshot['is_incomplete'])
        self.assertEqual(self.tender.estimates.count(), 1)
        state = product_editor(self.tender)
        state['items'][0]['quantity'] = '101'
        self.save(state)
        self.assertFalse(estimate.lines.get().requirements['card_edit']['known'])

    def test_saved_route_price_survives_manual_switch(self):
        from .models import TenderEstimate, TenderLine
        original = TenderEstimate.objects.create(tender=self.tender, owner=self.user, tender_number='x', name='Original')
        TenderLine.objects.create(estimate=original, commercial_item=self.good, name='Сумка', quantity=100, nmck_unit=100, material_unit=30,
                                  requirements={'source_item_id': self.source.pk, 'production': {'stage': 'training_dialogue', 'route': {'processes': [{'id': 'goods'}]}, 'costs': [{'step_id': 'goods', 'amount_total': '3000'}]}})
        state = product_editor(self.tender)
        state['items'][0].update(mode='manual', cost_entry='parts', material='50')
        self.save(state)
        state = product_editor(self.tender)
        state['items'][0]['mode'] = 'route'
        self.save(state)
        line = self.tender.estimates.latest('pk').lines.get()
        self.assertEqual(line.material_unit, 30)
        self.assertTrue(line.requirements['card_edit']['known'])
        self.assertEqual(original.lines.get().material_unit, 30)

    def test_total_entry_and_route_result_do_not_overwrite_manual_price(self):
        import json
        from .product_editing import save_route_prices
        state = product_editor(self.tender)
        state['items'][0].update(mode='manual', cost_entry='total', total='42', nmck='100')
        self.save(state)
        estimate = self.tender.estimates.latest('pk')
        line = estimate.lines.get()
        production = {'stage': 'training_dialogue', 'route': {'processes': [{'id': 'supply'}]},
                      'costs': [{'step_id': 'supply', 'amount_total': '3000'}],
                      'totals': {'material_unit': '25', 'application_unit': '5', 'logistics_unit': '0'}}
        posted = {'id': line.pk, 'name': line.name, 'quantity': str(line.quantity), 'nmck_unit': str(line.nmck_unit),
                  'group_key': '', 'group_name': '', 'material_unit': '999', 'requirements': {'production': production}}
        updated = save_route_prices(self.user, estimate, {'lines_json': json.dumps([posted])})
        self.assertEqual(updated.lines.get().material_unit, 25)
        state = product_editor(self.tender)
        state['items'][0]['mode'] = 'route'
        self.save(state)
        line = self.tender.estimates.latest('pk').lines.get()
        self.assertEqual(line.material_unit + line.application_unit + line.logistics_unit, 30)
        self.assertTrue(line.requirements['card_edit']['known'])

    def test_unmaterialized_notice_can_be_edited_and_all_items_excluded(self):
        tender = Tender.objects.create(purchase_number='notice-only', title='Извещение', notification_raw=notification([raw_item('Блокнот', '10')], []))
        state = product_editor(tender)
        self.assertTrue(state['items'][0]['key'].startswith('notice-'))
        state['items'][0]['name'] = 'Рабочий блокнот'
        save_products(self.user, tender.pk, state)
        self.assertEqual(product_editor(tender)['items'][0]['name'], 'Рабочий блокнот')
        tender2 = Tender.objects.create(purchase_number='notice-exclude', title='Извещение', notification_raw=notification([raw_item('Ручка', '10')], []))
        state = product_editor(tender2)
        state['items'] = []
        save_products(self.user, tender2.pk, state)
        self.assertEqual(product_editor(tender2)['items'], [])
        self.assertEqual(tender2.v2_source_items.get().original_text, 'Ручка')

    def test_component_removal_does_not_repurpose_historical_component(self):
        original_component = self.good.components.get()
        self.save(product_editor(self.tender))
        original_line = self.tender.estimates.get().lines.get()
        state = product_editor(self.tender)
        state['items'][0]['components'] = [dict(key='new-part', name='Лента', quantity='2', unit='шт', mode='manual', cost_entry='total', total='3')]
        self.save(state)
        component = self.good.components.get(status='active')
        state = product_editor(self.tender)
        state['items'][0]['components'] = []
        self.save(state)
        component.refresh_from_db()
        self.assertEqual(component.name, 'Лента')
        self.assertEqual(component.status, 'superseded')
        self.assertEqual(self.good.components.get(status='active').pk, original_component.pk)
        self.assertEqual(self.tender.estimates.get().lines.get(is_active=True).pk, original_line.pk)

    def test_edited_route_uses_working_inputs_and_retains_plan(self):
        from .models import ProcessDefinition, TenderComputeJob
        from .calculation_v2_pipeline import RouteDecision, route_tender_batch, source_route_snapshots
        state = product_editor(self.tender)
        state['items'][0].update(name='Сумка с печатью', quantity='200')
        self.save(state)
        process = ProcessDefinition.objects.create(name='Поставка', role=ProcessDefinition.ROLE_SUPPLY)
        class Router:
            def route(router, *, items, **kwargs):
                self.assertEqual(items[0].name, 'Сумка с печатью')
                self.assertEqual(items[0].effective_quantity, 200)
                return [RouteDecision(item.pk, (process.pk,), Decimal('0.9'), {}) for item in items]
        job = TenderComputeJob.objects.create(tender=self.tender)
        route_tender_batch(job, Router())
        component = self.good.components.get(status='active')
        self.assertTrue(component.route_plans.exists())
        self.assertIn(source_route_snapshots(self.tender)[self.source.pk]['state'], ('ready', 'needs_review'))
        self.source.refresh_from_db()
        self.assertEqual(self.source.quantity, 100)

    def test_manual_step_price_preserves_other_steps_and_latest_automatic_result(self):
        import json
        from django.urls import reverse
        from .models import ProcessDefinition, TenderComputeJob
        from .calculation_v2_pipeline import RouteDecision, route_tender_batch, source_route_snapshots
        from .product_editing import save_manual_step, save_route_prices

        self.save(product_editor(self.tender))
        first = ProcessDefinition.objects.create(name='Печать', role=ProcessDefinition.ROLE_PRODUCTION)
        second = ProcessDefinition.objects.create(name='Монтаж', role=ProcessDefinition.ROLE_PRODUCTION)

        class Router:
            def route(router, *, items, **kwargs):
                return [RouteDecision(item.pk, (first.pk, second.pk), Decimal('0.9'), {}) for item in items]

        job = TenderComputeJob.objects.create(tender=self.tender)
        route_tender_batch(job, Router())
        job.status = TenderComputeJob.Status.READY
        job.save(update_fields=['status'])
        snapshot = source_route_snapshots(self.tender)[self.source.pk]
        steps = snapshot['steps']
        costs = [
            {'step_id': steps[0]['id'], 'process_name': steps[0]['name'], 'amount_total': '1000', 'source': 'Автоматически'},
            {'step_id': steps[1]['id'], 'process_name': steps[1]['name'], 'amount_total': '2000', 'source': 'Автоматически'},
        ]
        production = {'stage': 'training_dialogue', 'route': {'processes': steps}, 'costs': costs,
                      'production_steps': {
                          str(steps[0]['id']): {'unit_cost': '10', 'total_cost': '1000', 'counterparty_name': 'Типография'},
                          str(steps[1]['id']): {'unit_cost': '20', 'total_cost': '2000', 'counterparty_name': 'Монтажники'},
                      },
                      'totals': {'material_unit': '30', 'application_unit': '0', 'logistics_unit': '0'}}
        save_products(self.user, self.tender.pk, product_editor(self.tender), route_updates={
            f'good-{self.good.pk}': {'values': {'material': '30', 'application': '0', 'logistics': '0'},
                                     'known': True, 'requirements': {'production': production}},
        }, route_only=True)
        snapshot = source_route_snapshots(self.tender)[self.source.pk]
        self.assertEqual(snapshot['state'], 'ready', snapshot)

        original_line_id = self.tender.estimates.get().lines.get().pk
        save_manual_step(self.user, self.tender.pk, self.source.pk, snapshot['plan_id'],
                         steps[0]['id'], 'unit', '15')
        line = self.tender.estimates.get().lines.get()
        self.assertEqual(line.pk, original_line_id)
        effective = line.requirements['production']
        self.assertEqual([cost['amount_total'] for cost in effective['costs']], ['1500.00', '2000'])
        self.assertEqual(effective['totals']['cost_total'], '3500.00')
        self.assertEqual(effective['manual_prices'][0]['actor_name'], 'editor')

        refreshed = deepcopy(production)
        refreshed['costs'][1]['amount_total'] = '3000'
        refreshed['production_steps'][str(steps[1]['id'])]['unit_cost'] = '30'
        refreshed['production_steps'][str(steps[1]['id'])]['total_cost'] = '3000'
        refreshed['totals']['material_unit'] = '40'
        posted = {'id': line.pk, 'name': line.name, 'quantity': str(line.quantity),
                  'nmck_unit': str(line.nmck_unit), 'group_key': '', 'group_name': '',
                  'requirements': {'production': refreshed}}
        save_route_prices(self.user, self.tender.estimates.get(), {'lines_json': json.dumps([posted])})
        self.assertEqual(self.tender.estimates.get().lines.get().pk, original_line_id)
        effective = self.tender.estimates.get().lines.get().requirements['production']
        self.assertEqual([cost['amount_total'] for cost in effective['costs']], ['1500.00', '3000'])

        self.client.force_login(self.user)
        card = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]),
                               {'analysis_snapshot': '1', 'full_card': '1'}, secure=True)
        self.assertEqual(card.status_code, 200)
        self.assertContains(card, 'data-manual-step-price')
        self.assertContains(card, 'Изменено вручную')
        self.assertContains(card, 'data-route-step-total')
        response = self.client.post(reverse('tender_selection:save_manual_step', args=[self.tender.pk]), {
            'source_id': self.source.pk, 'plan_id': snapshot['plan_id'], 'step_id': steps[0]['id'],
            'mode': 'unit', 'action': 'automatic',
        }, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['saved'], True)
        automatic = self.tender.estimates.get().lines.get().requirements['production']
        self.assertNotIn('manual_plan_id', automatic)
        self.assertEqual([cost['amount_total'] for cost in automatic['costs']], ['1000', '3000'])

    def test_first_manual_batch_price_on_unpriced_tender_via_endpoint(self):
        from django.urls import reverse
        from .models import ProcessDefinition, TenderComputeJob
        from .calculation_v2_pipeline import RouteDecision, route_tender_batch, source_route_snapshots
        stage = ProcessDefinition.objects.create(name='Закупка готового изделия')
        second = ProcessDefinition.objects.create(name='Тиснение')
        class Router:
            def route(self, *, items, **kwargs):
                return [RouteDecision(item.pk, (stage.pk, second.pk), Decimal('.9'), {}) for item in items]
        job = TenderComputeJob.objects.create(tender=self.tender)
        route_tender_batch(job, Router())
        self.assertFalse(self.tender.estimates.exists())
        snapshot = source_route_snapshots(self.tender)[self.source.pk]
        self.client.force_login(self.user)
        url = reverse('tender_selection:save_manual_step', args=[self.tender.pk])
        data = {'source_id': self.source.pk, 'plan_id': snapshot['plan_id'], 'step_id': snapshot['steps'][0]['id'], 'mode': 'total', 'amount': '1\u00a0000,10'}
        response = self.client.post(url, data, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['saved'])
        self.assertIsNotNone(response.json()['economy'])
        self.assertIn('summary', response.json()['economy'])
        self.assertFalse(response.json()['economy']['full_refresh_required'])
        self.assertEqual(response.json()['economy']['product']['route_steps'][0]['total'], '1000.10')
        self.assertEqual(Decimal(response.json()['economy']['total']['purchase_total']), Decimal('1000.10'))
        self.assertIn('revision', response.json()['editor'])
        estimate = self.tender.estimates.get()
        self.assertEqual(estimate.lines.get().material_unit, Decimal('10'))
        self.assertEqual(estimate.lines.get().requirements['production']['totals']['cost_total'], '1000.10')
        self.assertEqual(Decimal(estimate.summary_snapshot['purchase_total']), Decimal('1000.10'))
        original_line_id = estimate.lines.get().pk
        data.update(step_id=snapshot['steps'][1]['id'], mode='unit', amount='2')
        response = self.client.post(url, data, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['economy']['product']['finance']['purchase_total'], '1200.10')
        self.assertEqual(len(response.json()['economy']['product']['route_steps']), 2)
        self.assertIn('Чистая прибыль', response.json()['economy']['display']['results_html'])
        estimate.refresh_from_db()
        self.assertEqual(Decimal(estimate.summary_snapshot['purchase_total']), Decimal('1200.10'))
        line = estimate.lines.get()
        self.assertEqual(line.pk, original_line_id)
        self.assertEqual(len(line.requirements['production']['costs']), 2)
        self.assertEqual(line.requirements['production']['totals']['cost_total'], '1200.10')
        self.assertEqual(line.material_unit, Decimal('12'))
        data.update(action='automatic')
        response = self.client.post(url, data, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        estimate.refresh_from_db()
        self.assertEqual(Decimal(estimate.summary_snapshot['purchase_total']), Decimal('1000.10'))

    def test_price_save_keeps_document_color_and_source_order(self):
        from .product_editing import apply_working_products

        state = product_editor(self.tender)
        state['items'][0].update(mode='manual', cost_entry='parts', material='12')
        self.save(state)
        name_parts = [{'text': self.good.display_name, 'added': True}]
        items = [
            {'source_id': self.source.pk, 'name': self.good.display_name, 'name_parts': name_parts},
            {'name': 'Следующий товар'},
        ]

        rows = apply_working_products(self.tender, items, {})

        self.assertEqual([item['name'] for item in rows], [self.good.display_name, 'Следующий товар'])
        self.assertEqual(rows[0]['name_parts'], name_parts)
        self.assertEqual(rows[0]['commercial_id'], self.good.pk)

    def test_working_products_keep_source_set_hierarchy(self):
        from .product_editing import apply_working_products

        self.tender.notification_raw = notification([raw_item('Набор')], [])
        self.tender.save(update_fields=['notification_raw'])
        parent = TenderSourceItem.objects.create(
            tender=self.tender, source_key='set-parent', source_type='notification',
            original_text='Набор', quantity=1, unit='набор',
            metadata={'notification_index': 0},
        )
        self.source.parent = parent
        self.source.source_type = 'document_component'
        self.source.metadata = {
            'relationship': 'component', 'parent_display_name': 'Набор',
            'quantity_per_parent': '1',
        }
        self.source.save(update_fields=['parent', 'source_type', 'metadata'])
        self.good.provenance = {'card_edit': {'nmck': '', 'group': ''}}
        self.good.save(update_fields=['provenance'])

        rows = apply_working_products(self.tender, [{
            'source_id': self.source.pk, 'name': self.source.original_text,
            'quantity': self.source.quantity, 'unit': self.source.unit,
        }], {})

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['group_key'], parent.pk)
        self.assertEqual(rows[0]['parent_display_name'], 'Набор')
        self.assertEqual(rows[0]['original_item']['name'], 'Набор')

    def test_legacy_three_sets_manual_stage_update_preserves_estimate_and_reopens(self):
        from django.urls import reverse
        from .models import ComponentOperationStep, ProcessDefinition
        from .calculation_v2_pipeline import source_route_snapshots

        group_specs = [
            ('Набор 1', '150', '3766.67', '565000.50', [
                ('Короб деревянный 1', '700', '80', '20'),
                ('Шар 1 серебро', '300', '200', '10'),
                ('Варежки 1 красные', '400', '0', '15'),
            ]),
            ('Набор 2', '100', '3466.67', '346667', [
                ('Шарф 2', '600', '0', '15'),
                ('Термокружка 2 черная', '310', '270', '10'),
                ('Пакет 2 35х40', '200', '0', '10'),
            ]),
            ('Набор 3', '150', '4166.67', '625000.50', [
                ('Короб деревянный 3', '700', '80', '10'),
                ('Шар 3 красный', '300', '100', '10'),
                ('Варежки 3 синие', '400', '0', '15'),
                ('Термос 3 металл', '638', '100', '10'),
                ('Пакет 1 50х40', '200', '0', '10'),
            ]),
        ]
        notice_items, parents, goods = [], [], []
        for group_index, (group_name, quantity, price, total, members) in enumerate(group_specs):
            notice_item = raw_item(group_name, quantity)
            notice_item.update(price=price, sum=total)
            notice_items.append(notice_item)
            parent = TenderSourceItem.objects.create(
                tender=self.tender, source_key=f'set-{group_index}',
                source_type='notification', original_text=group_name,
                quantity=Decimal(quantity), unit='набор',
                metadata={'notification_index': group_index},
            )
            parents.append(parent)
            for name, material, application, logistics in members:
                if name == 'Шар 1 серебро':
                    source, good = self.source, self.good
                    source.parent = parent
                    source.source_type = 'document_extraction'
                    source.original_text = name
                    source.quantity, source.unit = Decimal(quantity), 'шт'
                    source.metadata = {'relationship': 'component', 'parent_display_name': group_name,
                                       'quantity_per_parent': '1'}
                    source.save()
                    good.display_name, good.quantity, good.unit = name, Decimal(quantity), 'шт'
                    good.provenance = {}
                    good.save()
                else:
                    source = TenderSourceItem.objects.create(
                        tender=self.tender, source_key=f'child-{len(goods)}',
                        source_type='document_extraction', original_text=name,
                        quantity=Decimal(quantity), unit='шт',
                        metadata={'relationship': 'component', 'parent_display_name': group_name,
                                  'quantity_per_parent': '1'},
                        parent=parent,
                    )
                    good = TenderCommercialItem.objects.create(
                        tender=self.tender, source_key=f'good-{len(goods)}',
                        display_name=name, quantity=Decimal(quantity), unit='шт',
                    )
                    good.source_items.add(source)
                goods.append((good, material, application, logistics))
        self.tender.notification_raw = notification(notice_items, [])
        self.tender.save(update_fields=['notification_raw'])

        state = product_editor(self.tender)
        costs_by_good = {
            good.pk: (material, application, logistics)
            for good, material, application, logistics in goods
        }
        for row in state['items']:
            material, application, logistics = costs_by_good[row['commercial_id']]
            row.update(mode='manual', cost_entry='parts', material=material,
                       application=application, logistics=logistics, nmck='')
        self.save(state)
        estimate = self.tender.estimates.get()
        self.assertEqual(Decimal(estimate.summary_snapshot['nmck_total']), Decimal('1536668.00'))
        self.assertEqual(Decimal(estimate.summary_snapshot['purchase_total']), Decimal('786200.00'))
        self.assertEqual(estimate.lines.count(), 11)
        self.assertEqual(len(estimate.summary_snapshot['groups']), 3)

        target_good = self.good
        target_component = target_good.components.get(status='active')
        plan = target_good.route_plans.create(component=target_component, status='planned')
        steps = []
        for position, name in enumerate(('Тираж', 'Сборка', 'Отделка', 'Контроль')):
            process = ProcessDefinition.objects.create(name=name, role=ProcessDefinition.ROLE_PRODUCTION)
            steps.append(ComponentOperationStep.objects.create(
                route_plan=plan, process=process, position=position,
            ))
        state = product_editor(self.tender)
        target_row = next(row for row in state['items'] if row['commercial_id'] == target_good.pk)
        target_row['mode'] = 'route'
        production_steps = [
            {'id': step.pk, 'process_id': step.process_id, 'name': step.process.name,
             'position': step.position} for step in steps
        ]
        save_products(self.user, self.tender.pk, state, route_updates={
            f'good-{target_good.pk}': {
                'values': {'material': '510', 'application': '0', 'logistics': '0'},
                'known': True,
                'requirements': {'production': {
                    'stage': 'training_dialogue', 'route': {'processes': production_steps},
                    'costs': [{'step_id': step.pk, 'amount_total': str(cost)}
                              for step, cost in zip(steps, (40000, 27000, 4500, 5000))],
                    'totals': {'material_unit': '510', 'application_unit': '0', 'logistics_unit': '0'},
                }},
            },
        })
        estimate.refresh_from_db()
        legacy_line = estimate.lines.exclude(commercial_item=target_good).first()
        legacy_requirements = dict(legacy_line.requirements)
        legacy_requirements['card_edit'] = {'mode': 'manual', 'known': True}
        legacy_line.requirements = legacy_requirements
        legacy_line.save(update_fields=['requirements'])
        line_ids = set(estimate.lines.values_list('pk', flat=True))

        self.client.force_login(self.user)
        snapshot = source_route_snapshots(self.tender, sources=[self.source])[self.source.pk]
        self.assertEqual(snapshot['state'], 'ready', snapshot)
        for step, mode, amount in zip(steps, ('unit', 'unit', 'unit', 'total'),
                                      ('300', '200', '35', '2000')):
            response = self.client.post(reverse('tender_selection:save_manual_step', args=[self.tender.pk]), {
                'source_id': self.source.pk, 'plan_id': snapshot['plan_id'],
                'step_id': step.pk, 'mode': mode, 'amount': amount,
            }, content_type='application/json', secure=True)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(response.json()['saved'])
            self.assertFalse(response.json()['economy']['full_refresh_required'])
            self.assertTrue(any(row['finance_key'].startswith('group-') for row in response.json()['economy']['lines']))
        economy = response.json()['economy']
        self.assertEqual(Decimal(economy['total']['purchase_total']), Decimal('791950'))

        estimate.refresh_from_db()
        self.assertEqual(set(estimate.lines.values_list('pk', flat=True)), line_ids)
        self.assertEqual(estimate.lines.count(), 11)
        self.assertEqual(Decimal(estimate.summary_snapshot['nmck_total']), Decimal('1536668.00'))
        self.assertEqual(Decimal(estimate.summary_snapshot['purchase_total']), Decimal('791950.00'))
        target_line = estimate.lines.get(commercial_item=target_good)
        self.assertEqual(len(target_line.requirements['production']['manual_prices']), 4)
        self.assertEqual(target_line.requirements['production']['totals']['cost_total'], '82250.00')
        legacy_line.refresh_from_db()
        self.assertEqual(legacy_line.material_unit, Decimal('700'))

        response = self.client.get(reverse('tender_selection:detail', args=[self.tender.pk]),
                                   {'analysis_snapshot': '1', 'full_card': '1'}, secure=True)
        self.assertEqual(response.status_code, 200)
        groups = response.context['display_item_groups']
        self.assertEqual(sorted(len(group['items']) for group in groups), [3, 3, 5])
        self.assertEqual(sum(group['finance']['nmck_total'] for group in groups), Decimal('1536668'))
        self.assertEqual(response.context['product_finance_totals']['purchase_total'], Decimal('791950'))

    def test_product_edit_and_route_refresh_preserve_existing_line_ids_and_other_prices(self):
        from .models import ProcessDefinition, ComponentOperationStep
        from .product_editing import reconcile_working_route_prices
        state = product_editor(self.tender)
        state['items'][0].update(mode='route', nmck='100')
        state['items'].append(dict(key='new-other', name='Другой товар', quantity='10', unit='шт',
            mode='manual', cost_entry='total', total='20', nmck='50', components=[]))
        self.save(state)
        estimate = self.tender.estimates.get()
        other = estimate.lines.exclude(commercial_item=self.good).get()
        before = (other.pk, other.material_unit, other.nmck_unit, other.requirements)
        plan = self.good.route_plans.create(component=self.good.components.get(status='active'))
        stage = ComponentOperationStep.objects.create(route_plan=plan,
            process=ProcessDefinition.objects.create(name='Изготовление'), position=1)
        production = {'stage': 'training_dialogue', 'route': {'processes': [{'id': stage.pk, 'name': 'Изготовление'}]},
                      'costs': [{'step_id': stage.pk, 'amount_total': '1000'}],
                      'totals': {'material_unit': '10', 'application_unit': '0', 'logistics_unit': '0'}}
        from .product_editing import save_route_prices
        import json
        ids = set(estimate.lines.values_list('pk', flat=True))
        posted = [{'id': line.pk, 'name': line.name, 'quantity': str(line.quantity),
                   'nmck_unit': str(line.nmck_unit), 'group_key': line.group_key, 'group_name': line.group_name,
                   'requirements': {'production': production} if line.commercial_item_id == self.good.pk else line.requirements}
                  for line in estimate.lines.all()]
        save_route_prices(self.user, estimate, {'lines_json': json.dumps(posted)})
        self.assertEqual(set(estimate.lines.values_list('pk', flat=True)), ids)
        other.refresh_from_db()
        self.assertEqual((other.pk, other.material_unit, other.nmck_unit, other.requirements), before)
        reconcile_working_route_prices(plan, plan.component)
        self.assertEqual(set(estimate.lines.values_list('pk', flat=True)), ids)
        other.refresh_from_db()
        self.assertEqual((other.pk, other.material_unit, other.nmck_unit, other.requirements), before)
        state = product_editor(self.tender)
        state['items'][0]['name'] = 'Уточнённый товар'
        save_products(self.user, self.tender.pk, state, route_only=True)
        self.assertEqual(set(estimate.lines.values_list('pk', flat=True)), ids)
        other.refresh_from_db()
        self.assertEqual(other.material_unit, before[1])

    def test_price_save_repairs_missing_source_group_in_place(self):
        # Reuse the actual three-set fixture and deliberately reproduce the
        # damaged PROD bindings before its manual-stage POST loop.
        self.test_legacy_three_sets_manual_stage_update_preserves_estimate_and_reopens()
        from .product_editing import _update_existing_route_cost
        estimate = self.tender.estimates.get()
        ids = set(estimate.lines.values_list('pk', flat=True))
        for line in estimate.lines.all():
            line.requirements.pop('source_group', None)
            line.requirements['card_edit']['nmck_known'] = False
            line.group_key = line.group_name = ''
            line.save(update_fields=['requirements', 'group_key', 'group_name'])
        self.good.refresh_from_db()
        update = self.good.provenance['card_edit']['route_price']
        _update_existing_route_cost(self.user, self.tender, self.good, self.good, update)
        estimate.refresh_from_db()
        self.assertEqual(set(estimate.lines.values_list('pk', flat=True)), ids)
        self.assertEqual(Decimal(estimate.summary_snapshot['nmck_total']), Decimal('1536668'))
        self.assertEqual(Decimal(estimate.summary_snapshot['purchase_total']), Decimal('791950'))
        self.assertEqual(len(estimate.summary_snapshot['groups']), 3)


    def test_route_structure_edit_keeps_prices_and_records_observation(self):
        from django.urls import reverse
        from .models import ComponentOperationStep, ProcessDefinition, TenderComputeJob, OwnerFeedbackEvent, OwnerInteraction, TenderComputeWorkUnit
        from .calculation_v2_pipeline import RouteDecision, route_tender_batch, source_route_snapshots
        from .product_editing import save_manual_step
        self.save(product_editor(self.tender))
        first = ProcessDefinition.objects.create(name='Вязание')
        second = ProcessDefinition.objects.create(name='Печать')
        replacement = ProcessDefinition.objects.create(name='Изделие под ключ')
        class Router:
            def route(router, *, items, **kwargs):
                return [RouteDecision(item.pk, (first.pk, second.pk), Decimal('.9'), {}) for item in items]
        job = TenderComputeJob.objects.create(tender=self.tender)
        route_tender_batch(job, Router())
        job.status = TenderComputeJob.Status.READY
        job.save(update_fields=['status'])
        route = source_route_snapshots(self.tender)[self.source.pk]
        a, b = route['steps']
        work = TenderComputeWorkUnit.objects.create(job=job, operation_step_id=b['id'],
            engine_key='test', dedupe_key='old-price', input_fingerprint='saved', result={'cost': '2000'})
        work.operation_steps.add(b['id'])
        save_manual_step(self.user, self.tender.pk, self.source.pk, route['plan_id'], a['id'], 'total', '1000')
        save_manual_step(self.user, self.tender.pk, self.source.pk, route['plan_id'], b['id'], 'total', '2000')
        line_id = self.tender.estimates.get().lines.get().pk
        self.client.force_login(self.user)
        url = reverse('tender_selection:save_route_structure', args=[self.tender.pk])
        payload = {'source_id': self.source.pk, 'plan_id': route['plan_id'], 'revision': [a['id'], b['id']],
                   'steps': [{'id': a['id'], 'process_id': first.pk}, {'id': b['id'], 'process_id': replacement.pk}]}
        response = self.client.post(url, payload, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('Изделие под ключ', response.json()['html'])
        self.assertFalse(response.json()['economy']['full_refresh_required'])
        self.assertEqual(Decimal(response.json()['economy']['total']['purchase_total']), Decimal('1000'))
        self.assertIn('data-route-edit', response.json()['html'])
        new = source_route_snapshots(self.tender)[self.source.pk]
        self.assertEqual(new['steps'][0]['id'], a['id'])
        self.assertNotEqual(new['steps'][1]['id'], b['id'])
        self.assertEqual(ComponentOperationStep.objects.get(pk=b['id']).status, 'superseded')
        work.refresh_from_db()
        self.assertEqual(work.operation_step_id, b['id'])
        self.assertEqual(list(work.operation_steps.values_list('pk', flat=True)), [b['id']])
        self.assertEqual(work.result, {'cost': '2000'})
        self.assertEqual(new['steps'][0]['price_total'], '1000.00')
        self.assertNotIn('price_total', new['steps'][1])
        line = self.tender.estimates.get().lines.get()
        self.assertEqual(line.pk, line_id)
        self.assertEqual(Decimal(line.requirements['production']['totals']['cost_total']), Decimal('1000'))
        self.assertFalse(line.requirements['card_edit']['known'])
        event = OwnerFeedbackEvent.objects.get(interaction__engine_key='manual_route')
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.interaction.status, 'route_observed')
        self.assertEqual(event.payload['before'][1]['process_id'], second.pk)
        self.assertEqual(event.payload['after'][1]['process_id'], replacement.pk)
        self.assertFalse(OwnerInteraction.objects.filter(engine_key='manual_route', status='open').exists())
        response = self.client.post(url, payload, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(OwnerFeedbackEvent.objects.filter(interaction__engine_key='manual_route').count(), 1)
        payload['revision'] = [step['id'] for step in new['steps']]
        payload['steps'] = [{'id': new['steps'][1]['id'], 'process_id': replacement.pk}]
        response = self.client.post(url, payload, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(source_route_snapshots(self.tender)[self.source.pk]['steps']), 1)
        self.assertEqual(ComponentOperationStep.objects.get(pk=a['id']).status, 'superseded')
        self.assertFalse(self.tender.estimates.get().lines.get().requirements['card_edit']['known'])

        # An additional step uses the same registry and remains unpriced.
        route = source_route_snapshots(self.tender)[self.source.pk]
        payload['revision'] = [step['id'] for step in route['steps']]
        payload['steps'].append({'id': None, 'process_id': first.pk})
        response = self.client.post(url, payload, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(source_route_snapshots(self.tender)[self.source.pk]['steps']), 2)
        self.assertEqual(OwnerFeedbackEvent.objects.filter(interaction__engine_key='manual_route').count(), 3)
        # A subsequent routing job reuses the owner's route without provider work.
        class NoRouter:
            def route(router, **kwargs):
                raise AssertionError('Manual structure must not be rebuilt')
        plan = ComponentRoutePlan.objects.get(pk=route['plan_id'])
        plan.status = 'stale'
        plan.save(update_fields=['status'])
        job = TenderComputeJob.objects.create(tender=self.tender)
        component = self.good.components.get(status='active')
        decisions = route_tender_batch(job, NoRouter(), _items=[component])
        self.assertEqual(list(decisions[0].process_ids), [replacement.pk, first.pk])
