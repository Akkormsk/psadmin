"""Presentation of saved product finances through the existing tender calculator."""
from collections import defaultdict
from decimal import Decimal

from .services import _parse_document_decimal, _money, sale_coefficient, calculate_tender, route_cost_complete as _cost_complete

COST_FIELDS = ('material_unit', 'application_unit', 'logistics_unit')
COLUMN_DEFINITIONS = (
    ('НМЦК', 'nmck_total', 'nmck_unit'),
    ('РРЦ', 'rrp_total', 'rrp_unit'),
    ('Себестоимость', 'purchase_total', 'purchase_unit'),
    ('Прибыль*', 'profit', 'profit_unit'),
)
STATE_LABELS = {
    'current': '', 'partial': 'Рассчитана часть', 'stale': 'Прежний расчёт',
    'unknown': 'Актуальность не подтверждена', 'unavailable': 'Нет расчёта',
}


def _source_decimal(value):
    number = _parse_document_decimal(value)
    return number if number is not None and number.is_finite() else None


def _finish(finance, quantity, reduction=None):
    if reduction is not None and finance['rrp_total'] is None and finance['nmck_total'] is not None:
        finance['rrp_total'] = _money(finance['nmck_total'] * sale_coefficient(reduction))
    for _, total_key, unit_key in COLUMN_DEFINITIONS:
        total = finance[total_key]
        if finance.get(unit_key) is None and total is not None and quantity and quantity > 0:
            finance[unit_key] = Decimal(str(total)) / quantity
    finance['label'] = STATE_LABELS[finance['state']]
    finance['cells'] = []
    for label, total, unit in COLUMN_DEFINITIONS:
        if total == 'purchase_total' and not finance['complete'] and finance[total] is not None:
            label = 'Себестоимость (часть)'
        saved = finance.get('saved_profit') if total == 'profit' else finance.get('saved_rrp') if total == 'rrp_total' else None
        provisional = finance[total] is None and saved is not None
        finance['cells'].append({'label': label, 'total': saved if provisional else finance[total],
            'unit': None if provisional else finance.get(unit), 'profit': total == 'profit', 'provisional': provisional})
    return finance


def _state(freshness, complete):
    if freshness != 'current':
        return freshness
    if complete:
        return 'current'
    return 'partial'


def _original(item):
    return {'nmck_total': _source_decimal(item.get('sum')), 'nmck_unit': _source_decimal(item.get('price')),
        'purchase_total': None, 'purchase_unit': None, 'rrp_total': None, 'rrp_unit': None,
        'profit': None, 'profit_unit': None, 'state': 'unavailable', 'complete': False}




def _has_known_cost(line, values):
    # A real zero-priced stage is evidence of a partial calculation, not absence.
    production = (line.get('requirements') or {}).get('production') or {}
    return (_cost_complete(line) or values['purchase_total'] != 0
            or any(cost.get('amount_total') is not None for cost in production.get('costs') or []))


def compact_financial_preview(user, tender, estimate, lines, calculated, summary, freshness,
                              notification_total, reduction, delivery, vat_rate):
    """Build the small finance response used by card previews and manual route prices."""
    rows = []
    seen_keys = set()
    full_refresh_required = not lines or freshness in ('stale', 'unknown')
    known_prices = bool(lines)
    complete = bool(lines)
    known_cost = False
    stale_line = False
    for line, values in zip(lines, calculated):
        requirements = line.get('requirements') or {}
        edit = requirements.get('card_edit') or {}
        source_id = requirements.get('source_item_id')
        finance_key = (f"component-{line['component_id']}" if line.get('component_id') else
                       f"source-{source_id}" if source_id is not None else
                       f"commercial-{line['commercial_item_id']}" if line.get('commercial_item_id') else None)
        if line.get('group_key') or not finance_key or finance_key in seen_keys:
            full_refresh_required = True
        if finance_key:
            seen_keys.add(finance_key)
        line_complete = _cost_complete(line)
        line_known_price = (values['nmck_total'] is None or line['nmck_unit'] > 0
                            or bool(edit.get('nmck_known')))
        known_prices = known_prices and line_known_price
        complete = complete and line_complete
        has_known_cost = _has_known_cost(line, values)
        known_cost = known_cost or has_known_cost
        state = _state(freshness, line_complete)
        if freshness == 'current' and not line_known_price:
            state = 'partial'
        if edit.get('mode') == 'route' and not edit.get('known') and edit.get('route_known'):
            state = 'stale'
        stale_line = stale_line or state == 'stale'
        finance = {
            'purchase_total': _source_decimal(values['purchase_total']) if has_known_cost else None,
            'purchase_unit': _source_decimal(values['purchase_unit']) if has_known_cost else None,
            'complete': line_complete, 'state': state,
        }
        if freshness == 'current' and line_known_price and values['nmck_total'] is not None:
            finance.update(
                nmck_total=_source_decimal(values['nmck_total']),
                nmck_unit=_source_decimal(line['nmck_unit']),
                rrp_total=_source_decimal(values['rrp_total']),
                rrp_unit=_source_decimal(values['rrp_unit']),
                profit=_source_decimal(values['profit']) if line_complete else None,
                profit_unit=_source_decimal(values['profit'] / line['quantity'])
                if line_complete and line['quantity'] else None,
            )
        rows.append({'finance_key': finance_key, 'finance': finance})

    economy_complete = complete and known_prices and freshness == 'current' and not stale_line
    overall_state = 'stale' if stale_line and freshness == 'current' else (
        freshness if freshness != 'current' or known_prices else 'partial')
    totals = {
        'nmck_total': summary['nmck_total'],
        'rrp_total': summary['rrp_total'],
        'purchase_total': summary['purchase_total'] if known_cost else None,
        'profit': summary['gross_profit'] if economy_complete else None,
        'state': overall_state,
        'complete': economy_complete,
    }
    from .tender_economy import economy_results_html, tender_economy
    economy = tender_economy(user, tender, estimate, totals, notification_total,
                             reduction, delivery, vat_rate)
    economy['results_html'] = economy_results_html(economy)
    return {
        'lines': rows,
        'total': {**totals, 'nmck_unit': None, 'rrp_unit': None, 'purchase_unit': None, 'profit_unit': None},
        'full_refresh_required': full_refresh_required,
        'economy': economy,
    }


def present_product_financials(items, groups, workspace, estimate, notification_total=None, *, default_reduction=None, actual_price=None, calculated_result=None):
    """Annotate existing display objects only; never create or save calculation data."""
    reduction = estimate.reduction_percent if workspace is not None and estimate is not None else default_reduction
    if actual_price is not None:
        reduction = None
    quoted_children = {id(item) for group in groups if not str(group["key"]).startswith("edit-") for item in group["items"]}
    for index, item in enumerate(items):
        if item.get('source_id') is not None:
            item['finance_key'] = f"source-{item['source_id']}"
        elif item.get('commercial_id'):
            item['finance_key'] = f"commercial-{item['commercial_id']}"
        else:
            item['finance_key'] = f'position-{index}'
        original = _original({} if id(item) in quoted_children else item)
        item['finance'] = _finish(original, _source_decimal(item.get('quantity')), reduction)
    for group in groups:
        group['finance_key'] = f"group-{group['key']}"
        original = group.get('original') or {}
        group['finance'] = _finish(_original(original), _source_decimal(original.get('quantity')), reduction)
    if workspace is None or estimate is None:
        return _finish(_original({'sum': notification_total}), None, reduction) if notification_total is not None else None
    lines = []
    for saved in workspace['lines']:
        line = {**saved}
        for key in ('quantity', 'nmck_unit', *COST_FIELDS):
            line[key] = Decimal(str(saved[key]))
        lines.append(line)
    calculated, summary = calculated_result if calculated_result is not None else calculate_tender(lines, estimate.reduction_percent,
        estimate.russia_delivery, estimate.vat_rate_snapshot, offer_total=actual_price)
    by_source, by_commercial, by_component, by_group = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for line, values in zip(lines, calculated):
        pair = (line, values)
        source_id = (line.get('requirements') or {}).get('source_item_id')
        if source_id is not None:
            by_source[source_id].append(pair)
        if line.get('commercial_item_id'):
            by_commercial[line['commercial_item_id']].append(pair)
        if line.get('component_id'):
            by_component[line['component_id']].append(pair)
        if line.get('group_key'):
            by_group[line['group_key']].append(pair)
    freshness = workspace['input_status'].get('financial_state', workspace['input_status']['state'])
    covered = set()
    for item in items:
        component_matches = [pair for child in item.get('components_detail', [])
                             for pair in by_component.get(child.get('component_id'), [])]
        if component_matches:
            group_key = component_matches[0][0].get('group_key')
            group_values = summary.get('groups', {}).get(group_key, {})
            complete = (len(component_matches) == len(item['components_detail'])
                        and len({line['id'] for line, _ in component_matches}) == len(component_matches)
                        and all(_cost_complete(line) for line, _ in component_matches))
            finance = _original(item)
            finance.update(complete=complete, state=_state(freshness, complete))
            known_costs = [values['purchase_total'] for line, values in component_matches if _has_known_cost(line, values)]
            finance['purchase_total'] = sum(known_costs) if known_costs else None
            if freshness == 'current' and group_values.get('nmck_total') is not None:
                finance.update(nmck_total=_source_decimal(group_values['nmck_total']),
                    rrp_total=_source_decimal(group_values.get('rrp_total')),
                    profit=_source_decimal(group_values.get('gross_profit')) if complete else None)
            if freshness in ('stale', 'unknown') and complete and group_values.get('nmck_total') is not None:
                finance['saved_profit'] = _source_decimal(group_values.get('gross_profit'))
            item['finance'] = _finish(finance, _source_decimal(item.get('quantity')), reduction)
            for child in item['components_detail']:
                matches = by_component.get(child.get('component_id'), [])
                if len(matches) != 1:
                    continue
                line, values = matches[0]
                child_finance = _original(child)
                child_finance.update(complete=_cost_complete(line), state=_state(freshness, _cost_complete(line)))
                if _has_known_cost(line, values):
                    child_finance.update(purchase_total=values['purchase_total'], purchase_unit=values['purchase_unit'])
                child['finance'] = _finish(child_finance, line['quantity'])
                covered.add(line['id'])
            continue
        matches = by_commercial[item['commercial_id']] if item.get('commercial_id') else by_source[item.get('source_id')]
        if len(matches) != 1:
            continue
        line, values = matches[0]
        complete = _cost_complete(line)
        covered.add(line['id'])
        finance = _original({} if id(item) in quoted_children else item)
        finance['complete'] = complete
        finance['state'] = _state(freshness, complete)
        if _has_known_cost(line, values):
            finance.update(purchase_total=values['purchase_total'], purchase_unit=values['purchase_unit'])
        if freshness == 'current':
            grouped_quote = values['nmck_total'] is None
            if grouped_quote or line['nmck_unit'] > 0 or line.get('requirements', {}).get('card_edit', {}).get('nmck_known'):
                finance.update(nmck_total=values['nmck_total'], nmck_unit=None if grouped_quote else line['nmck_unit'],
                    rrp_total=values['rrp_total'], rrp_unit=values['rrp_unit'], profit=values['profit'] if complete else None)
            else:
                finance['state'] = 'partial'
        if freshness in ('stale', 'unknown') and complete and values['nmck_total'] is not None and (
                line['nmck_unit'] > 0 or line.get('requirements', {}).get('card_edit', {}).get('nmck_known')):
            finance['saved_profit'] = values['profit']
        edit = line.get('requirements', {}).get('card_edit', {})
        if edit and not edit.get('known') and edit.get('mode') == 'route' and edit.get('route_known'):
            finance['state'] = 'stale'
        item['finance'] = _finish(finance, _source_decimal(item.get('quantity')) or line['quantity'], reduction)
    for group in groups:
        if str(group['key']).startswith('edit-'):
            child_finances = [item['finance'] for item in group['items']]
            finance = _original({})
            finance['complete'] = bool(child_finances) and all(child['complete'] for child in child_finances)
            finance['state'] = _state(freshness, finance['complete'])
            for _, total, _ in COLUMN_DEFINITIONS:
                known_values = [child[total] for child in child_finances if child[total] is not None]
                finance[total] = sum(known_values) if known_values and (total == 'purchase_total' or len(known_values) == len(child_finances)) else None
            if freshness in ('stale', 'unknown') and finance['complete'] and all(child.get('saved_profit') is not None for child in child_finances):
                finance['saved_profit'] = sum(child['saved_profit'] for child in child_finances)
            group['finance'] = _finish(finance, None)
            continue
        source_ids = [item.get('source_id') for item in group['items']]
        if not source_ids or None in source_ids or len(set(source_ids)) != len(source_ids):
            continue
        matches = []
        for key, members in by_group.items():
            ids = [(line.get('requirements') or {}).get('source_item_id') for line, _ in members]
            quote = members[0][0].get('requirements', {}).get('source_group') or {}
            if len(ids) == len(source_ids) and set(ids) == set(source_ids) and quote.get('source_item_id') == group['key']:
                matches.append((key, members, quote))
        if len(matches) != 1:
            continue
        key, members, quote = matches[0]
        values = summary.get('groups', {}).get(key)
        if values is None:
            continue
        complete = all(_cost_complete(line) for line, _ in members) and not values['is_incomplete']
        finance = _original(group.get('original') or {})
        finance['complete'] = complete
        finance['state'] = _state(freshness, complete)
        if any(_has_known_cost(line, calculated_values) for line, calculated_values in members):
            finance['purchase_total'] = Decimal(values['purchase_total'])
        if freshness == 'current':
            finance.update(nmck_total=_source_decimal(values['nmck_total']) if values['nmck_total'] is not None else finance['nmck_total'], rrp_total=_source_decimal(values['rrp_total']),
                profit=_source_decimal(values['gross_profit']) if complete else None)
        if freshness in ('stale', 'unknown') and complete and values['nmck_total'] is not None:
            finance['saved_profit'] = _source_decimal(values.get('gross_profit'))
        group['finance'] = _finish(finance, _source_decimal(quote.get('quantity')), reduction)

    if not lines or covered != {line['id'] for line in lines}:
        return None
    missing_items = any(item['finance']['state'] == 'unavailable' for item in items)
    complete = not missing_items and all(_cost_complete(line) for line in lines)
    finance = _original({'sum': notification_total})
    finance['complete'] = complete
    finance['state'] = _state(freshness, complete)
    if any(_has_known_cost(line, values) for line, values in zip(lines, calculated)):
        finance['purchase_total'] = summary['purchase_total']
    known_prices = not missing_items and all(values['nmck_total'] is None or values['nmck_total'] > 0 or line.get('requirements', {}).get('card_edit', {}).get('nmck_known') for line, values in zip(lines, calculated))
    groups_complete = all(not value['is_incomplete'] for value in summary.get('groups', {}).values())
    if freshness in ('stale', 'unknown') and complete and known_prices and groups_complete:
        finance['saved_profit'] = summary['gross_profit']
        finance['saved_rrp'] = summary['rrp_total']
        finance['saved_economy'] = {key: summary[key] for key in ('net_profit', 'roi')}
    if freshness == 'current':
        if not known_prices:
            finance['state'] = 'partial'
        if known_prices:
            finance.update(nmck_total=summary['nmck_total'], rrp_total=summary['rrp_total'],
                profit=summary['gross_profit'] if complete else None)
            if complete:
                finance['economy_amounts'] = {key: summary[key] for key in ('vat', 'all_expenses', 'net_profit', 'roi')}
    return _finish(finance, None)


def route_save_financial_preview(user, tender, estimate, lines, calculated, summary, freshness):
    """One response even for sets, legacy freshness and the first saved price.

    Reuse the card's financial presenter; project only fields it needs, not
    documents, routes, proposal comparisons, analytics or whole-card markup.
    """
    from django.db.models import Q
    from tender_selection.notification import parse_notification
    from .calculation_v2_pipeline import active_calculation_items
    from .document_enrichment import notification_origin, notification_quote_source
    from .models import TenderCommercialItem
    from .product_editing import apply_working_products
    from .tender_economy import tender_economy, economy_results_html
    from .services import actual_sale_price

    card = parse_notification(tender.notification_raw or {})
    notice = card.get('items', [])
    notification_total = (card.get('money') or {}).get('max_price')
    if notification_total is None:
        notification_total = tender.max_price
    sources = active_calculation_items(tender)
    commercial = list(tender.v2_commercial_items.filter(status='active').filter(
        Q(provenance__draft=False) | Q(provenance__draft__isnull=True)).prefetch_related('source_items').order_by('pk'))
    def original(source):
        origin = notification_origin(source, same_item=True) if source else None
        index = (origin.metadata or {}).get('notification_index') if origin else None
        return notice[index] if type(index) is int and 0 <= index < len(notice) else {}
    items = []
    if commercial and not any(source.source_type == 'document_extraction' for source in sources):
        for good in commercial:
            linked = list(good.source_items.all())
            source = linked[0] if len(linked) == 1 else None
            raw = original(source)
            quote = source and good.structure == TenderCommercialItem.Structure.SIMPLE and notification_quote_source(source) and good.quantity == source.quantity and str(good.unit or source.unit).strip().rstrip('.') == str(source.unit).strip().rstrip('.')
            items.append({'source_id': source.pk if source else None, 'commercial_id': good.pk,
                          'quantity': good.quantity, 'price': raw.get('price') if quote else None,
                          'sum': raw.get('sum') if quote else None})
    else:
        for source in sources:
            raw = original(source)
            origin = notification_origin(source)
            index = (origin.metadata or {}).get('notification_index') if origin else None
            quote = notification_quote_source(source)
            items.append({'source_id': source.pk, 'quantity': source.quantity if source.quantity is not None else raw.get('quantity'),
                          'price': raw.get('price') if quote else None, 'sum': raw.get('sum') if quote else None,
                          'group_key': origin.pk if origin and source.metadata.get('relationship') == 'component' else None,
                          'original_item': notice[index] if type(index) is int and 0 <= index < len(notice) else {}})
    if not items:
        items = [dict(item) for item in notice]
    items = apply_working_products(tender, items, {}, finance_only=True)
    groups = {}
    for item in items:
        key = item.get('group_key')
        if key:
            groups.setdefault(key, {'key': key, 'original': item.get('original_item', {}), 'items': []})['items'].append(item)
    totals = present_product_financials(items, list(groups.values()),
        {'lines': lines, 'input_status': {'state': freshness, 'financial_state': freshness}},
        estimate, notification_total, actual_price=actual_sale_price(tender), calculated_result=(calculated, summary))
    economy = tender_economy(user, tender, estimate, totals, notification_total,
                             estimate.reduction_percent, estimate.russia_delivery, estimate.vat_rate_snapshot)
    economy['results_html'] = economy_results_html(economy)
    rows = [{'finance_key': item['finance_key'], 'finance': item['finance']}
            for item in [*items, *groups.values(), *(child for item in items for child in item.get('components_detail', []))]
            if item.get('finance_key') and item.get('finance')]
    return {'lines': rows, 'total': totals or _finish(_original({'sum': notification_total}), None),
            'full_refresh_required': False, 'economy': economy}
