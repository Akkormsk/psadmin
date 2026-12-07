from types import SimpleNamespace
import json
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import skipUnless

from django.template.loader import render_to_string
from django.test import SimpleTestCase


class ProductWorkspaceTests(SimpleTestCase):
    def test_product_editor_keeps_add_separate_from_edit_actions(self):
        html = render_to_string('tender_selection/_product_editor.html', {
            'tender': SimpleNamespace(pk=7), 'display_item_count': 2,
            'product_editor': {'revision': 'test', 'items': []},
        })
        self.assertEqual(html.count('data-product-add'), 1)
        self.assertIn('data-product-edit-actions class="ts-product-edit-actions"', html)
        self.assertNotIn('+ Добавить товар', html)

    @skipUnless(os.environ.get('PSADMIN_DOM_NODE_PATH'), 'Optional lightweight DOM dependencies not supplied')
    def test_saved_route_client_flow_uses_real_rendered_script_without_network(self):
        result = {'stage': 'training_dialogue', 'session_id': 1, 'route': {'processes': [
            {'id': 'stock', 'name': 'Закупка', 'kind': 'catalog', 'details': []},
            {'id': 'print', 'name': 'Печать', 'kind': 'production', 'process_id': 1, 'details': []},
            {'id': 'pack', 'name': 'Упаковка', 'kind': 'other', 'details': []}]},
            'catalog_steps': {'stock': {'catalog_selection': {'price': '0', 'cost_total': '0',
                'supplier_name': 'Поставщик <тест>'}}},
            'production_steps': {'print': {'counterparty_name': 'Печатник <тест>', 'unit_cost': '12.50',
                'total_cost': '1250', 'price_source_type': 'internal_calculator'}}}
        fixture = {'result': result,
            'script': render_to_string('tender_selection/_product_calculation_script.html'),
            'route': render_to_string('tender_selection/_product_route.html', {
                'tender': SimpleNamespace(pk=7), 'route': {'state': 'ready', 'label': 'Маршрут',
                    'assumption': 'Уточняется материал', 'interaction': {'options': ['Вариант'], 'url': '/answer'},
                    'steps': [{'id': 1, 'position': 1, 'name': 'Печать'}]}})}
        from django.conf import settings
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'route.json'
            path.write_text(json.dumps(fixture, ensure_ascii=False))
            checked = subprocess.run(['node', str(settings.BASE_DIR / 'scripts/check_product_route_ui.cjs'), str(path)],
                env={**os.environ, 'NODE_PATH': os.environ['PSADMIN_DOM_NODE_PATH']}, capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

    def render_workspace(self, source_id=42, regime_status='unknown'):
        item = {
            'source_id': source_id, 'commercial_id': 12, 'name': 'Блокнот', 'quantity': 100, 'unit': 'шт.',
            'national_regime': {'status': regime_status},
            'tz_rows': [{'name': 'Формат', 'value': 'А5'}],
            'composition_question': 'Выберите состав', 'composition_question_id': 9,
            'composition_options': ['С обложкой', 'Без обложки'],
            'production_route': {'source_item_id': 42, 'label': 'Маршрут готов', 'state': 'ready'},
            'components': [{'name': 'Обложка', 'quantity_per_parent': 1, 'unit': 'шт.'}],
        }
        group = {
            'key': 17, 'name': 'Подарочный набор',
            'name_parts': [{'text': 'Подарочный набор'}], 'items': [item],
            'original': {'quantity': 100, 'unit': 'набор', 'price': 250, 'sum': 25000},
            'national_regime': {'status': regime_status}, 'supply_kind': 'kit',
        }
        return render_to_string('tender_selection/_analysis_result.html', {
            'tender': SimpleNamespace(pk=7), 'display_items': [item],
            'display_item_groups': [group], 'display_item_count': 1,
        })

    def test_group_and_component_have_separate_workspaces(self):
        html = self.render_workspace()
        self.assertIn('data-products-workspace', html)
        self.assertIn('data-product-key="source-42"', html)
        self.assertIn('data-product-edit-key="good-12"', html)
        self.assertIn('data-product-key="group-17"', html)
        self.assertIn('Формат', html)
        self.assertIn('А5', html)
        self.assertIn('Обложка', html)
        self.assertIn('data-product-close', html)
        self.assertEqual(html.count('id="owner-question-9"'), 1)
        self.assertNotIn('data-source-route=', html)
        self.assertEqual(html.count('data-product-calculation-body'), 1)
        self.assertIn('data-owner-answer', html)
        self.assertNotIn('data-build-route', html)

    def test_empty_products_do_not_create_an_empty_inspector(self):
        html = render_to_string('tender_selection/_analysis_result.html', {
            'tender': SimpleNamespace(pk=7),
        })
        self.assertNotIn('data-products-workspace', html)
        html = render_to_string('tender_selection/_analysis_result.html', {
            'tender': SimpleNamespace(pk=7), 'product_editor': {'revision': 'test', 'items': []},
            'display_item_count': 0,
        })
        self.assertIn('data-products-workspace', html)

    def test_group_component_without_source_keeps_matching_selection_key(self):
        html = self.render_workspace(source_id=None)
        self.assertIn('data-product-key="group-17-0"', html)
        self.assertIn('data-product-target="group-17-0"', html)

    def test_quantity_tz_and_conditional_gisp_placeholder(self):
        html = self.render_workspace()
        self.assertIn('<span class="ts-product-quantity">100</span>', html)
        self.assertIn('<span class="ts-product-unit">шт.</span>', html)
        self.assertIn('<summary>Техническое задание · 1</summary>', html)
        self.assertIn('data-regime-indicator', html)
        self.assertIn('Количество', html)
        self.assertNotIn('ts-product-list-regime', html)
        self.assertNotIn('class="ts-product-gisp"', html)
        html = self.render_workspace(regime_status='restriction')
        self.assertEqual(html.count('class="ts-product-gisp"'), 2)
        self.assertIn('<summary>ГИСП · подобрать реестровый номер</summary>', html)
        self.assertNotIn('type="search"', html)
        self.assertNotIn('Наименование или реестровый номер', html)
        self.assertIn('disabled>Подобрать продукцию</button>', html)
        self.assertIn('По описанию и ТЗ товара', html)
        self.assertIn('Ещё не подобран', html)
        self.assertIn('Подключим позже', html)

    def test_1875_tooltip_keeps_the_actual_regime_and_none_is_not_green(self):
        from .national_regime import annotation
        for status in ('ban', 'restriction', 'advantage', 'none', 'unknown'):
            regime = annotation(status)
            html = render_to_string('tender_selection/_regime_indicator.html', {'regime': regime})
            self.assertIn('data-regime="' + status + '"', html)
            self.assertIn(regime['label'], html)
            self.assertIn(regime['description'], html)
            self.assertIn('ts-national-pill ts-national-pill--', html)
            self.assertIn('aria-hidden="true">1875</span>', html)
            self.assertNotIn('ts-regime-dot', html)
        html = render_to_string('tender_selection/_1875.html', {'regime': annotation('none')})
        self.assertIn('ts-national-pill--gray', html)
        self.assertNotIn('ts-national-pill--green', html)

    def test_saved_route_uses_the_existing_chain_and_expandable_step_blocks(self):
        route = {'state': 'ready', 'label': 'Маршрут · 2 этапа', 'steps': [
            {'id': 1, 'position': 1, 'name': 'Закупка', 'description': 'Подбор продукции'},
            {'id': 2, 'position': 2, 'name': 'Печать', 'description': 'Нанесение'}]}
        html = render_to_string('tender_selection/_product_route.html', {'route': route})
        self.assertIn('<ol class="training-route__steps" data-route-steps>', html)
        self.assertIn('data-route-steps', html)
        self.assertEqual(html.count('class="training-route__step"'), 2)
        self.assertNotIn('Предварительно', html)
        from html.parser import HTMLParser
        class DisabledButtons(HTMLParser):
            def __init__(self):
                super().__init__()
                self.buttons = []
                self.current_button = None

            def handle_starttag(self, tag, attrs):
                if tag == 'button':
                    self.current_button = {'disabled': 'disabled' in dict(attrs), 'text': ''}

            def handle_data(self, data):
                if self.current_button is not None:
                    self.current_button['text'] += data

            def handle_endtag(self, tag):
                if tag == 'button' and self.current_button is not None:
                    self.buttons.append(self.current_button)
                    self.current_button = None

        buttons = DisabledButtons()
        buttons.feed(html)
        self.assertEqual(
            [button['text'].strip() for button in buttons.buttons if button['disabled']],
            ['Настроить этап', 'Настроить этап'],
        )
        self.assertNotIn('0,00', html)

    def test_only_one_route_step_stays_open(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / 'static/tender_selection/products.js').read_text()
        calculation_script = (root / 'templates/tender_selection/_product_calculation_script.html').read_text()
        snapshot_script = (root / 'static/tender_selection/product-editing.js').read_text()
        self.assertIn("event.target.closest('.training-route__steps > li > details.training-route__step > summary')", script)
        self.assertIn("if (step !== selected) step.open = false", script)
        detail = (root / 'templates/tender_selection/detail.html').read_text()
        self.assertNotIn('{% include "tender_selection/_product_calculation_script.html" %}', detail)
        self.assertIn("const openStep=stepId?String(stepId):current.querySelector('[data-step-id][open]')", snapshot_script)

    def test_manual_price_post_reads_form_action_attribute(self):
        root = Path(__file__).resolve().parents[1]
        template = (root / 'templates/tender_selection/_manual_step_price.html').read_text()
        script = (root / 'static/tender_selection/product-editing.js').read_text()
        self.assertIn('name="action" value="set"', template)
        self.assertIn("fetch(form.getAttribute('action')", script)
        self.assertNotIn('fetch(form.action', script)

    def test_missing_finance_snapshot_uses_accessible_info_indicator(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / 'static/tender_selection/products.js').read_text()
        self.assertNotIn("status.textContent='Состав изменился'", script)
        self.assertIn("status.textContent='ⓘ'", script)
        self.assertIn("status.setAttribute('aria-label',message)", script)
        self.assertIn("status.setAttribute('tabindex','0')", script)

    def test_failed_document_binding_does_not_invent_route_operations(self):
        message = 'Сведения документов не сопоставлены с товарами.'
        html = render_to_string('tender_selection/_product_route.html', {
            'route': {'state': 'pending', 'steps': [], 'label': 'Маршрут не построен'},
            'route_blocked_reason': message})
        self.assertIn(message, html)
        self.assertNotIn('class="training-route__step"', html)

    def test_route_alternatives_hidden_until_hermes(self):
        html = render_to_string('tender_selection/_product_route.html', {
            'tender': SimpleNamespace(pk=7),
            'route': {'state': 'ready', 'plan_id': 1,
                      'interaction': {'question': 'Рабочее решение для маршрута',
                                      'options': ['С закупкой', 'Без закупки'],
                                      'selected': 'С закупкой', 'url': '/answer'},
                      'steps': [{'id': 1, 'position': 1, 'name': 'Закупка',
                                 'price_total': '12000', 'price_unit': '120'}]}})
        self.assertNotIn('data-owner-answer', html)
        self.assertNotIn('Рабочее решение для маршрута', html)
        self.assertNotIn('Без закупки', html)
        self.assertIn('Закупка', html)
        self.assertIn('data-route-step-total', html)


    def test_risk_panel_displays_existing_factor_levels_without_inventing_ratings(self):
        risk = {'risk_level': 'high', 'risk_facts': {'documents_sufficient': True, 'batch_days': 5},
                'risk_factors': [{'level': 'high', 'code': 'short_batch', 'text': 'Короткий срок заявки'},
                                 {'level': 'medium', 'code': 'item_1875_confirmation', 'text': 'Подтвердить происхождение'}],
                'application_security': '1%', 'contract_security': '5%', 'penalties': 'По контракту',
                'execution_deadline': {'date': '31.12.2026'}, 'legal_risks': 'Сохранённое заключение'}
        html = render_to_string('tender_selection/_risk_block.html', {'risk': risk, 'risk_docs': ['Контракт.pdf']})
        self.assertIn('data-risk-level="high"', html)
        self.assertIn('5 кал. дн. на заявку', html)
        self.assertIn('Короткий срок заявки', html)
        self.assertIn('Подтвердить происхождение', html)
        self.assertIn('Сохранённое заключение', html)
        self.assertIn('Контракт.pdf', html)
        from tender_selection.templatetags.tender_selection_extras import risk_panel
        rows = {row['key']: row for row in risk_panel(risk)['rows']}
        self.assertEqual(rows['deadlines']['level'], 'high')
        self.assertEqual(rows['national']['level'], 'medium')
        self.assertEqual(rows['security']['level'], 'unknown')
        self.assertEqual(rows['penalties']['level'], 'unknown')
        self.assertEqual(rows['samples']['label'], 'Нет оценки')
        self.assertNotIn('ts-risk-chip--low', html)

    def test_risk_panel_distinguishes_incomplete_and_stale_assessments(self):
        from tender_selection.templatetags.tender_selection_extras import risk_panel
        for flag in ('preliminary', 'degraded', 'stale'):
            with self.subTest(flag=flag):
                risk = {'risk_level': 'low', flag: True, 'risk_facts': {'documents_sufficient': True}}
                html = render_to_string('tender_selection/_risk_block.html', {'risk': risk})
                self.assertIn('data-risk-level="unknown"', html)
                self.assertNotIn('aria-current="true"', html)
        risk = {'risk_level': 'high', 'stale': True, 'risk_factors': [
            {'code': 'samples', 'level': 'high', 'text': 'Старый фактор'}]}
        self.assertEqual(risk_panel(risk)['level'], 'unknown')
        self.assertEqual(risk_panel(risk)['factors'][0]['level'], 'unknown')
        self.assertEqual(risk_panel({'risk_level': 'low', 'risk_facts': {
            'documents_sufficient': True}})['level'], 'low')
        empty = render_to_string('tender_selection/_risk_block.html', {})
        self.assertNotIn('data-risk-level', empty)

    def test_route_status_renders_missing_route_without_exception(self):
        for context in ({}, {'route': {}}, {'route': {'state': 'pending', 'steps': []}}):
            with self.subTest(context=context):
                html = render_to_string('tender_selection/_product_route.html', context)
                self.assertIn('Маршрут не построен', html)
                self.assertNotIn('class="training-route__step"', html)

    def test_route_states_keep_saved_operations_and_unknown_executor_explicit(self):
        for state, message in (
            ('stale', 'Маршрут нужно проверить'),
            ('building', 'Маршрут строится'),
            ('ready', 'Материал требует уточнения'),
        ):
            with self.subTest(state=state):
                html = render_to_string('tender_selection/_product_route.html', {'route': {
                    'state': state, 'assumption': 'Материал требует уточнения', 'steps': [
                        {'id': 1, 'position': 1, 'name': 'Печать'}]}})
                self.assertIn(message, html)
                self.assertNotIn('Допущение маршрута</summary>', html)
                self.assertIn('data-product-route-context', html)
                self.assertIn('data-route-executor>Не выбран', html)
                self.assertIn('data-route-price-source>Не задан', html)
                self.assertIn('class="training-route__step"', html)
                self.assertIn('— / ед.', html)
                self.assertNotIn('0,00', html)

    def test_route_footer_distinguishes_no_cost_zero_partial_and_saved_cost(self):
        for state, total, unit, complete, label in (
            ('unavailable', None, None, False, 'Себестоимость товара'),
            ('current', 0, 0, True, 'Себестоимость товара'),
            ('partial', 120, 12, False, 'Себестоимость товара'),
            ('stale', 120, 12, True, 'Себестоимость товара'),
        ):
            with self.subTest(state=state):
                html = render_to_string('tender_selection/_product_financials.html', {
                    'finance_view': 'footer', 'finance': {'state': state, 'purchase_total': total,
                        'purchase_unit': unit, 'complete': complete}})
                self.assertIn(label, html)
                if total is None:
                    self.assertNotIn('0,00', html)
                elif total == 0:
                    self.assertEqual(html.count('0,00'), 2)

    def test_working_route_never_renders_legacy_apply_or_assumptions(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        detail = (root / 'templates/tender_selection/detail.html').read_text()
        self.assertNotIn('{% include "tender_selection/_product_calculation_script.html" %}', detail)
        route = {'state': 'ready', 'plan_id': 1, 'assumption': 'Уточняется материал', 'steps': [
            {'id': 1, 'position': 1, 'name': 'Печать', 'price_total': '100', 'price_unit': '1',
             'executor_name': 'Типография', 'price_source_label': 'Ручной ввод'}]}
        html = render_to_string('tender_selection/_product_route.html', {'route': route})
        self.assertIn('Типография', html)
        self.assertIn('100', html)
        self.assertNotIn('Применить себестоимость', html)
        self.assertNotIn('Допущение маршрута</summary>', html)
        self.assertIn('Уточняется материал', html)

    def test_historical_removed_price_warning_does_not_pollute_working_route(self):
        warning = 'Из маршрута исключены этапы с сохранёнными ценами.'
        route = {'state': 'stale', 'price_warning': warning, 'steps': [
            {'id': 1, 'position': 1, 'name': 'Закупка', 'price_total': '12000.01', 'price_unit': '120'},
            {'id': 2, 'position': 2, 'name': 'Тиснение', 'price_total': '2000', 'price_unit': '20'}]}
        html = render_to_string('tender_selection/_product_route.html', {'route': route})
        self.assertNotIn(warning, html)
        self.assertIn('Маршрут нужно проверить', html)
        self.assertEqual(html.count('class="training-route__step"'), 2)
        self.assertIn('Закупка', html)
        self.assertIn('Тиснение', html)

    def test_money_keeps_currency_attached_in_product_and_route(self):
        from tender_selection.templatetags.tender_selection_extras import rub_precise
        amount = rub_precise('12000.01')
        self.assertEqual(amount, '12\u202f000,01\u00a0₽')
        route = {'state': 'ready', 'steps': [{'id': 1, 'position': 1, 'name': 'Закупка', 'price_total': '12000.01', 'price_unit': '120'}]}
        html = render_to_string('tender_selection/_product_route.html', {'route': route})
        self.assertIn(amount, html)
        html = render_to_string('tender_selection/_product_financials.html', {'finance_view': 'footer', 'finance': {'purchase_total': '12000.01', 'purchase_unit': '120'}})
        self.assertIn(amount, html)


class MarketChartsSmokeTests(SimpleTestCase):
    def test_three_charts_keep_the_same_sample_and_mark_missing(self):
        from types import SimpleNamespace as Row
        from .market_presentation import market_charts
        tender = Row(customer_inn='1', max_price=200000)
        rows = [Row(discount_pct=d, nmck=p, participants_count=n, customer_inn=c)
                for d,p,n,c in [(10,100000,2,'1'),(20,200000,None,'2'),(30,None,4,'1'),(40,300000,5,'3')]]
        result = market_charts(rows, tender)
        self.assertEqual(sum(row['count'] for row in result['bars']), 4)
        self.assertEqual(result['q1_value'], 17.5)
        self.assertEqual(result['q3_value'], 32.5)
        self.assertEqual(result['price']['count'], 3)
        self.assertEqual(result['participants']['missing'], 1)
        self.assertEqual(result['same_customer_count'], 2)


    def test_route_editor_keeps_compact_numbered_chain(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        template = (root / 'templates/tender_selection/_product_route_section.html').read_text()
        script = (root / 'static/tender_selection/product-editing.js').read_text()
        css = (root / 'static/tender_selection/product-editing.css').read_text()
        self.assertIn('class="training-route__steps" data-route-draft', template)
        self.assertIn('class="ts-route-edit-actions"', template)
        self.assertIn('training-route__step ts-route-edit-row', script)
        self.assertIn('renumber(form)', script)
        self.assertIn("select.dataset.customized='true'", script)
        self.assertIn('grid-template-columns:22px minmax(0,1fr) 30px', css)
        self.assertIn('flex:1 1 0;min-width:0;width:100%', css)


    def test_route_saves_do_not_fetch_another_card_and_background_protects_drafts(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / 'static/tender_selection/product-editing.js').read_text()
        economy = (root / 'static/tender_selection/economy.js').read_text()
        base = (root / 'templates/base.html').read_text()
        self.assertNotIn('tsRefreshProductSnapshot(', script.split('async function tsPostManualPrice', 1)[1])
        handler = economy.split("document.addEventListener('ps-manual-price-saved'", 1)[1].split('function schedule', 1)[0]
        self.assertNotIn('tsRefreshProductSnapshot', handler)
        self.assertIn('applyFinances(economy.lines', handler)
        self.assertIn('mutation !== routeMutation || hasLocalEdits(target)', base)
        self.assertIn('[data-manual-step-price]:not([hidden])', base)
        self.assertIn('[data-route-structure-editor]:not([hidden])', base)
