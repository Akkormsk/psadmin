"""Edit one working calculation; keep original source evidence read-only."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from tender_selection.models import Tender
from .models import CalculationComponent, TenderCommercialItem, TenderEstimate, TenderLine, TenderSettings, TenderSourceItem
from .source_memory import signature
from .input_freshness import conditions_fingerprint
from .services import calculate_tender

COST_FIELDS = ('material', 'application', 'logistics')


def input_basis(good):
    return signature({'name': good.display_name, 'quantity': str(good.quantity.normalize()) if good.quantity is not None else None, 'unit': good.unit,
                      'requirements': good.requirements,
                      'components': list(good.components.filter(status='active').order_by('pk').values(
                          'pk', 'name', 'quantity_per_parent', 'unit', 'requirements', 'parent_id'))})


def _source_group_context(tender, source, notice_items=None):
    metadata = source.metadata if isinstance(source.metadata, dict) else {}
    if metadata.get('relationship') != 'component' or not source.parent_id:
        return None
    from .document_enrichment import notification_origin
    origin = notification_origin(source)
    if origin is None or origin.pk == source.pk:
        return None
    if notice_items is None:
        from tender_selection.notification import parse_notification
        notice_items = parse_notification(tender.notification_raw or {}).get('items', [])
    index = (origin.metadata or {}).get('notification_index')
    original = notice_items[index] if type(index) is int and 0 <= index < len(notice_items) else {}
    candidates = tender.v2_source_items.filter(
        is_active=True, metadata__relationship='component',
    ).select_related('parent').order_by('pk')
    member_ids = [
        item.pk for item in candidates
        if notification_origin(item) == origin
    ]
    if source.pk not in member_ids:
        return None
    group_name = str(metadata.get('parent_display_name') or origin.original_text).strip()
    if not group_name:
        return None
    return {
        'key': origin.pk,
        'name': group_name,
        'original': deepcopy(original),
        'quote': {
            'source_item_id': origin.pk,
            'member_source_ids': member_ids,
            'quantity': str(original.get('quantity') or ''),
            'unit': str(original.get('unit') or ''),
            'price': str(original.get('price') or ''),
            'sum': str(original.get('sum') or ''),
            'component_quantity': str(source.quantity) if source.quantity is not None else '',
        },
    }



def component_basis(component):
    return signature({'name': component.name,
                      'quantity': str(component.quantity_per_parent.normalize()),
                      'batch_quantity': str(component.commercial_item.quantity.normalize()) if component.commercial_item.quantity is not None else None,
                      'unit': component.unit, 'requirements': component.requirements, 'parent_id': component.parent_id})


def _row(obj, kind, saved_line=None):
    saved = deepcopy((obj.provenance or {}).get('card_edit', {}))
    cost = saved.get('manual', {})
    row = {'key': f'{kind}-{obj.pk}', 'name': obj.display_name if kind == 'good' else obj.name,
           'quantity': '' if kind == 'good' and obj.quantity is None else str(obj.quantity if kind == 'good' else obj.quantity_per_parent),
           'unit': obj.unit, 'mode': saved.get('mode', 'route'), 'nmck': saved.get('nmck', ''),
           'group': saved.get('group', saved_line.group_name if saved_line else ''), 'components': [],
           'cost_entry': saved.get('cost_entry', 'parts' if cost.get('application') or cost.get('logistics') else 'total'),
           'total': cost.get('total', cost.get('material', ''))}
    for field in COST_FIELDS:
        row[field] = cost.get(field, '')
    route = saved.get('route_price')
    row['route_label'] = 'Цена маршрута неизвестна.'
    if route and route.get('known'):
        quantity = obj.quantity if kind == 'good' else obj.effective_quantity
        row['route_label'] = 'Сохранённая цена маршрута.' if _route_price_matches_batch(route, quantity, obj.unit, saved_line) else 'Проверьте объём сохранённой цены.'
    if saved_line and not saved:
        row['nmck'] = str(saved_line.nmck_unit)
        if not saved_line.requirements.get('production') and any(getattr(saved_line, field + '_unit') > 0 for field in COST_FIELDS):
            row['mode'] = 'manual'
            row['cost_entry'] = 'parts'
            row['total'] = ''
            row.update({field: str(getattr(saved_line, field + '_unit')) for field in COST_FIELDS})
    return row



def _matching_line(lines, *, good=None, component=None, source_id=None):
    historical = [line for line in lines if not line.is_active]
    lines = [line for line in lines if line.is_active]
    if good is not None:
        matches = [line for line in lines if line.commercial_item_id == good.pk]
        if not matches and good.structure == TenderCommercialItem.Structure.SIMPLE:
            component_ids = {item.pk for item in good.components.all() if item.status == 'active'}
            matches = [line for line in lines if line.component_id in component_ids]
    elif component is not None:
        matches = [line for line in lines if line.component_id == component.pk]
    else:
        matches = []
    if not matches and source_id:
        matches = [line for line in lines if not line.commercial_item_id and not line.component_id and line.requirements.get('source_item_id') == source_id]
    if not matches:
        if good is not None:
            matches = [line for line in historical if line.commercial_item_id == good.pk]
        elif component is not None:
            matches = [line for line in historical if line.component_id == component.pk]
    if len(matches) > 1:
        raise ValueError('У товара несколько несопоставленных строк расчёта. Проверьте связи перед редактированием.')
    return matches[0] if matches else None


def _source_row(source, lines, notice, *, component=False):
    from .document_enrichment import notification_quote_source
    model = SimpleNamespace(pk=source.pk, display_name=source.original_text, name=source.original_text,
                            quantity=source.quantity, quantity_per_parent=source.metadata.get('quantity_per_parent', '1'),
                            unit=source.unit, provenance={})
    row = _row(model, 'component' if component else 'good', _matching_line(lines, source_id=source.pk))
    row['key'] = ('component-source-' if component else 'source-') + str(source.pk)
    row['source_ids'] = [source.pk]
    row['source_locked'] = not component and source.source_type != 'manual'
    row['source_label'] = 'Исходная позиция закупки' if row['source_locked'] else ('Добавлен вручную' if not component else '')
    quote = notification_quote_source(source)
    index = quote.metadata.get('notification_index') if quote else None
    if not component and row['nmck'] == '' and type(index) is int and 0 <= index < len(notice):
        price = notice[index].get('price')
        row['nmck'] = '' if price is None else str(price)
    return row

def product_editor(tender, *, include_units=True):
    goods = list(tender.v2_commercial_items.filter(status='active').filter(Q(provenance__draft=False) | Q(provenance__draft__isnull=True)).prefetch_related('components', 'source_items').order_by('pk'))
    estimate = tender.estimates.order_by('-updated_at', '-pk').first()
    lines = list(estimate.lines.filter(is_active=True)) if estimate else []
    from tender_selection.notification import parse_notification
    notice = parse_notification(tender.notification_raw or {}).get('items', [])
    rows, represented = [], set()
    for good in goods:
        linked = list(good.source_items.all())
        represented.update(source.pk for source in linked)
        previous = _matching_line(lines, good=good, source_id=linked[0].pk if len(linked) == 1 else None)
        row = _row(good, 'good', previous)
        row['commercial_id'] = good.pk
        row['source_ids'] = [source.pk for source in linked]
        row['source_locked'] = bool(linked) and any(source.source_type != 'manual' for source in linked)
        row['source_label'] = 'Исходная позиция закупки' if row['source_locked'] else 'Добавлен вручную'
        if row['nmck'] == '' and not good.provenance.get('card_edit') and len(linked) == 1:
            from .document_enrichment import notification_quote_source
            quote_source = notification_quote_source(linked[0])
            notice_index = quote_source.metadata.get('notification_index') if quote_source else None
            if type(notice_index) is int and 0 <= notice_index < len(notice):
                value = notice[notice_index].get('price')
                row['nmck'] = '' if value is None else str(value)
        if good.structure != TenderCommercialItem.Structure.SIMPLE:
            row['components'] = []
            for component in good.components.all():
                if component.status != 'active':
                    continue
                previous = _matching_line(lines, component=component, source_id=component.source_item_id)
                child = _row(component, 'component', previous)
                child['parent_key'] = f'component-{component.parent_id}' if component.parent_id else None
                child['source_ids'] = [component.source_item_id] if component.source_item_id else []
                row['components'].append(child)
        rows.append(row)
    # Excluded working goods still own their source evidence.
    represented.update(tender.v2_commercial_items.filter(status='excluded').values_list('source_items__pk', flat=True))
    from .calculation_v2_pipeline import active_calculation_items
    for source in active_calculation_items(tender):
        if source.pk not in represented:
            row = _source_row(source, lines, notice)
            row['components'] = [_source_row(child, lines, notice, component=True) for child in source.derived_items.filter(is_active=True, source_type='document_component').order_by('pk')]
            rows.append(row)
    if not rows and not tender.v2_commercial_items.exists() and not tender.v2_source_items.exists():
        from tender_selection.notification import parse_notification
        for index, source in enumerate(parse_notification(tender.notification_raw or {}).get('items', [])):
            rows.append({'key': f'notice-{index}', 'name': source.get('name', ''), 'quantity': str(source.get('quantity') or ''),
                         'unit': source.get('unit', ''), 'mode': 'route', 'nmck': str(source.get('price') or ''),
                         'material': '', 'application': '', 'logistics': '', 'group': '', 'components': [],
                         'source_locked': True, 'source_label': 'Исходная позиция закупки'})
    revision = signature({'items': rows, 'goods': [(g.pk, g.updated_at, input_basis(g)) for g in goods],
                          'sources': list(tender.v2_source_items.values('pk', 'created_at', 'is_active', 'requirements', 'metadata', 'quantity', 'unit')),
                          'notice': tender.notification_raw, 'conditions': tender.conditions,
                          'estimate': (estimate.pk, estimate.updated_at) if estimate else None})
    from .units import okei_units
    return {'items': rows, 'revision': revision, **({'units': okei_units()} if include_units else {})}


def _number(value, *, optional=False, positive=False):
    if optional and value in (None, ''):
        return None
    try:
        number = Decimal(str(value).replace(',', '.'))
        if not number.is_finite() or number < 0 or positive and number <= 0:
            raise ValueError
        # Use the existing model's decimal precision and storage limit.
        field = TenderCommercialItem._meta.get_field('quantity')
        if number >= Decimal(10) ** (field.max_digits - field.decimal_places):
            raise ValueError
        return number
    except (ValueError, TypeError, InvalidOperation):
        raise ValueError('Укажите корректные количество и цены.') from None



def manual_values(row):
    if row.get('cost_entry', 'parts') == 'total':
        total = _number(row.get('total'), optional=True)
        return {'material': total, 'application': None, 'logistics': None}
    return {field: _number(row.get(field), optional=True) for field in COST_FIELDS}


def _validate(rows, allowed, *, components=False):
    if not isinstance(rows, list):
        raise ValueError('Некорректный перечень товаров.')
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Некорректная позиция.')
        key = row.get('key')
        if not isinstance(key, str) or key in seen or key not in allowed and not key.startswith('new-'):
            raise ValueError('Товар отсутствует или указан повторно.')
        seen.add(key)
        for field in ('name', 'unit'):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError('Заполните название и единицу измерения.')
        if len(row['unit']) > CalculationComponent._meta.get_field('unit').max_length or len(row['name']) > TenderLine._meta.get_field('name').max_length:
            raise ValueError('Сократите название или единицу измерения.')
        quantity = _number(row.get('quantity'), optional=not components, positive=True)
        quantity_field = CalculationComponent._meta.get_field('quantity_per_parent') if components else TenderCommercialItem._meta.get_field('quantity')
        if quantity is not None and quantity != quantity.quantize(Decimal(1).scaleb(-quantity_field.decimal_places)):
            raise ValueError('Количество содержит слишком много знаков после запятой.')
        price = _number(row.get('nmck'), optional=True)
        if price is not None and price != price.quantize(Decimal('0.01')):
            raise ValueError('Укажите цены с точностью до копейки.')
        if row.get('mode') not in ('route', 'manual'):
            raise ValueError('Выберите способ определения себестоимости.')
        if row.get('cost_entry', 'parts') not in ('total', 'parts'):
            raise ValueError('Выберите ввод общей суммы или детализации.')
        prices = list(manual_values(row).values())
        if any(price is not None and price != price.quantize(Decimal('0.01')) for price in prices):
            raise ValueError('Укажите цены с точностью до копейки.')
        if row['mode'] == 'manual' and all(price is None for price in prices):
            raise ValueError('Укажите ручную себестоимость.')
        if components and row.get('components'):
            raise ValueError('Вложенный состав требует отдельного согласования.')
        if not isinstance(row.get('group', ''), str) or len(row.get('group', '')) > TenderLine._meta.get_field('group_name').max_length:
            raise ValueError('Сократите название группы.')


def _remember(obj, row, user):
    previous = deepcopy(obj.provenance or {})
    edit = previous.get('card_edit', {})
    history = edit.get('history', [])
    history = [*history, {'at': timezone.now().isoformat(), 'actor_id': user.pk,
                         'name': getattr(obj, 'display_name', getattr(obj, 'name', '')),
                         'quantity': str(getattr(obj, 'quantity', getattr(obj, 'quantity_per_parent', ''))),
                         'unit': obj.unit, 'previous': {key: edit[key] for key in ('mode', 'manual', 'nmck', 'group') if key in edit}}]
    previous['card_edit'] = {'mode': row['mode'], 'cost_entry': row.get('cost_entry', 'parts'), 'nmck': row.get('nmck', ''), 'group': row.get('group', ''),
                             'manual': {field: row.get(field, '') for field in (*COST_FIELDS, 'total')}, 'history': history}
    obj.provenance = previous


def _route_price_matches_batch(route, quantity, unit, previous=None):
    """Saved route prices belong to the working batch, not a requirement hash."""
    if not route.get('known') or quantity is None or quantity <= 0:
        return False
    production = (route.get('requirements') or {}).get('production') or {}
    priced_quantity = route.get('price_quantity', production.get('quantity'))
    priced_unit = route.get('price_unit')
    if priced_quantity is None and previous is not None:
        old_edit = (previous.requirements or {}).get('card_edit') or {}
        if old_edit.get('mode') != 'manual' and (not old_edit or old_edit.get('known')):
            priced_quantity = previous.quantity
            priced_unit = previous.requirements.get('source_unit', unit)
    try:
        same_quantity = priced_quantity is not None and Decimal(str(priced_quantity)) == quantity
    except (ValueError, ArithmeticError, TypeError):
        same_quantity = False
    return same_quantity and (priced_unit is None or str(priced_unit).strip().casefold() == str(unit).strip().casefold())


def _remember_price_batch(route, quantity, unit):
    if quantity is not None:
        route['price_quantity'] = str(quantity)
        route['price_unit'] = unit
    return route


def _seed_price_batch(route, previous):
    # A legacy price without its batch can inherit only an existing, priced
    # route-mode line; a changed/unknown quantity must not become certified.
    if previous is not None and route.get('price_quantity') is None:
        edit = (previous.requirements or {}).get('card_edit') or {}
        if _route_price_matches_batch(route, previous.quantity, previous.requirements.get('source_unit', ''), previous) and edit.get('mode') != 'manual':
            production = (route.get('requirements') or {}).get('production') or {}
            route['price_quantity'] = str(production.get('quantity') or previous.quantity)
            if previous.requirements.get('source_unit'):
                route['price_unit'] = previous.requirements['source_unit']
    return route


def _route_price(good, previous, unchanged):
    stored = (good.provenance or {}).get('card_edit', {}).get('route_price')
    if stored:
        return stored
    if previous:
        edit = previous.requirements.get('card_edit', {})
        if edit.get('route_price'):
            return edit['route_price']
        if edit.get('mode') == 'manual' or not previous.requirements.get('production'):
            return {'values': {}, 'known': False, 'basis': None, 'requirements': {}}
        from .product_financials import _cost_complete
        old_values = {field + '_unit': getattr(previous, field + '_unit') for field in COST_FIELDS}
        complete = _cost_complete({'name': previous.name, 'quantity': previous.quantity, 'requirements': previous.requirements, **old_values})
        return {'values': {field: str(getattr(previous, field + '_unit')) for field in COST_FIELDS},
                'known': complete,
                'basis': input_basis(good) if unchanged else None,
                'price_quantity': str(previous.quantity), 'price_unit': previous.requirements.get('source_unit', good.unit),
                'requirements': deepcopy(previous.requirements)}
    return {'values': {}, 'known': False, 'basis': None, 'requirements': {}}


@transaction.atomic
def save_products(user, tender_id, state, *, route_updates=None, route_only=False):
    if not user.is_superuser:
        raise PermissionDenied
    tender = Tender.objects.select_for_update().get(pk=tender_id)
    if tender.status == Tender.DISMISSED:
        raise ValueError('Сначала верните тендер из архива.')
    list(tender.estimates.select_for_update().values_list('pk', flat=True))
    current = product_editor(tender)
    if not isinstance(state, dict) or state.get('revision') != current['revision']:
        raise ValueError('Товары или расчёт изменились. Откройте редактирование заново.')
    rows = deepcopy(state.get('items'))
    if route_only and isinstance(rows, list):
        confirmations = state.get('confirmations') if isinstance(state.get('confirmations'), dict) else {}
        confirmed_quantity = set(confirmations.get('quantity', []))
        confirmed_nmck = set(confirmations.get('nmck', []))
        confirmed_exclusions = set(confirmations.get('exclusions', []))
        old_rows = {row['key']: row for row in current['items']}
        submitted_keys = {row.get('key') for row in rows if isinstance(row, dict)}
        unconfirmed = [key for key, old in old_rows.items()
                       if old.get('source_locked') and key not in submitted_keys and key not in confirmed_exclusions]
        if unconfirmed:
            raise ValueError('Подтвердите исключение исходного товара.')
        def normalize(row, old):
            if not isinstance(row, dict):
                raise ValueError('Некорректная позиция.')
            if old.get('source_locked') and row.get('quantity', '') != old.get('quantity', '') and row.get('key') not in confirmed_quantity:
                raise ValueError('Подтвердите изменение количества из извещения.')
            if old.get('source_locked') and row.get('nmck', '') != old.get('nmck', '') and row.get('key') not in confirmed_nmck:
                raise ValueError('Подтвердите изменение НМЦК из извещения.')
            # Editing the composition never changes the cost mode of another product.
            row.update(mode=old.get('mode', 'route'), cost_entry=old.get('cost_entry', 'parts'))
            for field in (*COST_FIELDS, 'total'):
                row[field] = old.get(field, '')
            children = {child['key']: child for child in old.get('components', [])}
            for child in row.get('components', []):
                normalize(child, children.get(child.get('key'), {}))
        prior = old_rows
        for row in rows:
            normalize(row, prior.get(row.get('key'), {}))
    allowed = {row['key']: row for row in current['items']}
    _validate(rows, allowed)
    for row in rows:
        old = allowed.get(row['key'], {})
        _validate(row.get('components', []), {c['key'] for c in old.get('components', [])}, components=True)
    from .calculation_v2_pipeline import ingest_source_items, build_commercial_items, active_calculation_items
    if not tender.v2_source_items.exists() and any(row['key'].startswith('notice-') for row in current['items']):
        ingest_source_items(tender)
    goods = list(tender.v2_commercial_items.exclude(status='draft').prefetch_related('source_items', 'components'))
    represented = {s.pk for good in goods for s in good.source_items.all()}
    missing = [s for s in active_calculation_items(tender) if s.pk not in represented]
    if missing:
        goods += build_commercial_items(tender=tender, sources=missing)
    by_key = {f'good-{good.pk}': good for good in goods}
    for good in goods:
        for source in good.source_items.all():
            by_key[f'source-{source.pk}'] = good
            if source.source_type == 'notification' and 'notification_index' in source.metadata:
                by_key[f"notice-{source.metadata['notification_index']}"] = good
    previous = tender.estimates.order_by('-updated_at', '-pk').first()
    old_lines = list(previous.lines.all()) if previous else []
    if previous and previous.status == TenderEstimate.Status.FINALIZED:
        raise ValueError('Расчёт зафиксирован. Изменение рабочего состава требует отдельного решения.')
    kept, changed, saved = set(), [], []
    for row in rows:
        good = by_key.get(row['key'])
        if good is None and not row['key'].startswith('new-'):
            raise ValueError('Не удалось сопоставить рабочую позицию с источником.')
        if good is None:
            good = TenderCommercialItem(tender=tender, source_key='manual:' + uuid4().hex)
        before = input_basis(good) if good.pk else None
        previous_structure = good.structure
        linked = set(good.source_items.values_list('pk', flat=True)) if good.pk else set()
        old_line = _matching_line(old_lines, good=good, source_id=next(iter(linked)) if len(linked) == 1 else None) if good.pk else None
        route = deepcopy((good.provenance or {}).get('card_edit', {}).get('route_price'))
        old_component_basis = {c.pk: component_basis(c) for c in good.components.all()} if good.pk else {}
        _remember(good, row, user)
        good.display_name, good.quantity, good.unit = row['name'].strip(), _number(row['quantity'], optional=True, positive=True), row['unit'].strip()
        good.status = 'active'
        good.structure = TenderCommercialItem.Structure.COMPOSITE if row.get('components') else TenderCommercialItem.Structure.SIMPLE
        good.save()
        if not good.source_items.exists():
            source = TenderSourceItem.objects.create(tender=tender, source_type='manual', source_key=good.source_key,
                original_text=good.display_name, quantity=good.quantity, unit=good.unit,
                requirements=deepcopy(good.requirements), provenance={'actor_id': user.pk, 'kind': 'manual_product'})
            good.source_items.add(source)
        kept.add(good.pk)
        component_ids = []
        existing_components = {f'component-{c.pk}': c for c in good.components.all()}
        existing_components.update({f'component-source-{c.source_item_id}': c for c in good.components.all() if c.source_item_id})
        for index, child in enumerate(row.get('components', [])):
            component = existing_components.get(child['key']) or CalculationComponent(commercial_item=good)
            stored_route = deepcopy((component.provenance or {}).get('card_edit', {}).get('route_price'))
            component_line = _matching_line(old_lines, component=component, source_id=component.source_item_id) if component.pk else None
            _remember(component, child, user)
            component.name, component.unit = child['name'].strip(), child['unit'].strip()
            component.quantity_per_parent = _number(child['quantity'], positive=True)
            component.sort_order, component.status = index, 'active'
            if component.source_item_id is None:
                component.source_item = TenderSourceItem.objects.create(tender=tender, source_type='document_component',
                    source_key='manual-component:' + uuid4().hex, parent=good.source_items.first(),
                    original_text=component.name, quantity=component.effective_quantity, unit=component.unit,
                    requirements=deepcopy(component.requirements), metadata={'quantity_per_parent': str(component.quantity_per_parent)},
                    provenance={'actor_id': user.pk, 'kind': 'manual_component'})
            component.save()
            basis = component_basis(component)
            if stored_route is None:
                old = component_line
                from .product_financials import _cost_complete
                stored_route = {'values': {field: str(getattr(old, field + '_unit')) for field in COST_FIELDS} if old else {},
                                'known': bool(old and _cost_complete({'name': old.name, 'quantity': old.quantity,
                                    'requirements': old.requirements, **{field + '_unit': getattr(old, field + '_unit') for field in COST_FIELDS}})),
                                'basis': basis if old_component_basis.get(component.pk) == basis else None,
                                'price_quantity': str(old.quantity) if old else None, 'price_unit': old.requirements.get('source_unit', component.unit) if old else None,
                                'requirements': deepcopy(old.requirements) if old else {}}
            if route_updates and f'component-{component.pk}' in route_updates:
                stored_route = _remember_price_batch({**route_updates[f'component-{component.pk}'], 'basis': basis}, component.effective_quantity, component.unit)
            component.provenance['card_edit']['route_price'] = _seed_price_batch(stored_route, component_line)
            component.save(update_fields=['provenance'])
            component_ids.append(component.pk)
        if any(c.parent_id and c.pk in component_ids and c.parent_id not in component_ids for c in good.components.all()):
            raise ValueError('Сначала исключите вложенные компоненты выбранного состава.')
        if row.get('components'):
            good.components.exclude(pk__in=component_ids).update(status='superseded')
        elif previous_structure != TenderCommercialItem.Structure.SIMPLE:
            good.components.filter(status='active').update(status='superseded')
            source = good.source_items.first()
            component, _ = good.components.get_or_create(source_item=source, parent__isnull=True,
                defaults={'parent': None, 'name': good.display_name, 'unit': good.unit})
            component.name, component.unit, component.requirements = good.display_name, good.unit, deepcopy(good.requirements)
            component.quantity_per_parent, component.status = Decimal('1'), 'active'
            component.save()
        elif good.components.filter(status='active').exists():
            component = good.components.get(status='active')
            component.name, component.unit, component.requirements = good.display_name, good.unit, deepcopy(good.requirements)
            component.quantity_per_parent = Decimal('1')
            component.save()
        else:
            CalculationComponent.objects.create(commercial_item=good, source_item=good.source_items.first(), name=good.display_name, unit=good.unit, requirements=deepcopy(good.requirements))
        unchanged = before == input_basis(good)
        route = route or _route_price(good, old_line, unchanged)
        if route_updates and f'good-{good.pk}' in route_updates:
            route = route_updates[f'good-{good.pk}']
            route['basis'] = input_basis(good)
            _remember_price_batch(route, good.quantity, good.unit)
        good.provenance['card_edit']['route_price'] = _seed_price_batch(route, old_line)
        good.save(update_fields=['provenance'])
        if not unchanged:
            changed.append(good.pk)
        saved.append((good, row, route, old_line))
    excluded = [good.pk for good in goods if good.pk not in kept and good.status == 'active']
    for good in goods:
        if good.pk in excluded:
            good.status = 'excluded'
            good.provenance = {**good.provenance, 'card_edit': {**good.provenance.get('card_edit', {}), 'excluded_by': user.pk}}
            good.save(update_fields=['status', 'provenance', 'updated_at'])
    from .tender_data import mark_tender_inputs_changed
    if changed or excluded:
        mark_tender_inputs_changed(tender, commercial_ids=changed + excluded)
    if previous:
        estimate = previous
        estimate.name = tender.title[:300]
        estimate.tender_number = tender.purchase_number
        estimate.save(update_fields=['name', 'tender_number', 'updated_at'])
    else:
        settings = TenderSettings.objects.first() or TenderSettings()
        estimate = TenderEstimate.objects.create(tender=tender, owner=user,
            name=tender.title[:300], tender_number=tender.purchase_number,
            reduction_percent=settings.default_reduction_percent,
            russia_delivery=0, vat_rate_snapshot=settings.vat_rate)
    retained = set()
    def write_line(old, **fields):
        # Only explicitly changed composition may remove a known subject.
        # Prices and reordering never change an existing row's identity.
        fields['sort_order'] = len(retained)
        fields['is_active'] = True
        if old is None:
            line = TenderLine.objects.create(estimate=estimate, **fields)
        else:
            if old.pk in retained:
                raise ValueError('Неоднозначная связь товара со строкой расчёта.')
            for field, value in fields.items():
                setattr(old, field, value)
            old.save(update_fields=list(fields))
            line = old
        retained.add(line.pk)
        return line

    lines = []
    from tender_selection.notification import parse_notification
    notice_items = parse_notification(tender.notification_raw or {}).get('items', [])
    for good, row, route, old_line in saved:
        nmck = _number(row.get('nmck'), optional=True)
        sources = list(good.source_items.all())
        source_group = _source_group_context(tender, sources[0], notice_items) if len(sources) == 1 else None
        preserve_source_group = bool(source_group and row.get('group', '') in ('', source_group['name']))
        if row['mode'] == 'route' and row.get('components'):
            components = list(good.components.filter(status='active').select_related('commercial_item'))
            source_id = sources[0].pk
            quote = {'source_item_id': source_id, 'member_source_ids': [c.source_item_id for c in components],
                     'quantity': str(good.quantity) if good.quantity is not None else None, 'unit': good.unit,
                     'price': str(nmck) if nmck is not None else None,
                     'sum': str(nmck * good.quantity) if nmck is not None and good.quantity is not None else None}
            for component in components:
                edit = component.provenance['card_edit']
                component_route = edit['route_price']
                manual = edit['mode'] == 'manual'
                values = manual_values({**edit['manual'], 'cost_entry': edit.get('cost_entry', 'parts')}) if manual else {
                    field: _number(component_route['values'].get(field), optional=True) for field in COST_FIELDS}
                old = _matching_line(old_lines, component=component, source_id=component.source_item_id)
                known = any(value is not None for value in values.values()) if manual else _route_price_matches_batch(component_route, component.effective_quantity, component.unit, old)
                known = known and good.quantity is not None and component.parent_id is None
                requirements = deepcopy(component_route.get('requirements') or (old.requirements if old else {}))
                requirements.update(source_item_id=component.source_item_id, source_unit=component.unit,
                    source_requirements=deepcopy(component.requirements),
                    source_group={**quote, 'component_quantity': str(component.effective_quantity or 0)},
                    card_edit={'basis': input_basis(good), 'mode': edit['mode'], 'known': known,
                               'nmck_known': nmck is not None and good.quantity is not None,
                               'route_known': bool(component_route.get('known'))})
                write_line(old, commercial_item=None, component=component, name=component.name,
                    quantity=component.effective_quantity or 0, nmck_unit=0,
                    requirements=requirements,
                    group_key=f'source-{source_id}', group_name=good.display_name,
                    product_url=old.product_url if old else '', comment=old.comment if old else '',
                    **{field + '_unit': value or 0 for field, value in values.items()})
            continue
        manual = row['mode'] == 'manual'
        values = manual_values(row) if manual else {field: _number(route['values'].get(field), optional=True) for field in COST_FIELDS}
        known = any(value is not None for value in values.values()) if manual else _route_price_matches_batch(route, good.quantity, good.unit, old_line)
        known = known and good.quantity is not None
        requirements = deepcopy(old_line.requirements) if old_line else {}
        if len(sources) == 1:
            requirements['source_item_id'] = sources[0].pk
        if route.get('requirements', {}).get('production'):
            requirements['production'] = deepcopy(route['requirements']['production'])
        if preserve_source_group:
            requirements.update(source_item_id=sources[0].pk, source_group=source_group['quote'])
        elif source_group:
            requirements.pop('source_group', None)
        requirements.update(source_requirements=deepcopy(good.requirements), source_unit=good.unit,
                            card_edit={'basis': input_basis(good), 'mode': row['mode'], 'known': known,
                                       'nmck_known': nmck is not None and good.quantity is not None,
                                       'route_known': bool(route.get('known'))})
        if preserve_source_group:
            group_key, group_name = f"source-{source_group['key']}", source_group['name']
        else:
            group_key = ((old_line.group_key if old_line and old_line.group_name == row.get('group') else 'group-' + signature(row['group'])[:32])
                         if row.get('group') else '')
            group_name = row.get('group', '')
        line = write_line(old_line, commercial_item=good, component=None, name=good.display_name,
            quantity=good.quantity or 0, nmck_unit=nmck or 0, requirements=requirements,
            product_url=old_line.product_url if old_line else '', comment=old_line.comment if old_line else '',
            group_key=group_key, group_name=group_name,
            **{field + '_unit': value or 0 for field, value in values.items()})
    obsolete = [line for line in old_lines if line.is_active and line.pk not in retained]
    if any(not line.commercial_item_id and not line.component_id for line in obsolete):
        raise ValueError('Есть старые строки без однозначной связи с товарами. Расчёт не изменён.')
    if route_updates and obsolete:
        raise ValueError('Обновление цен не должно удалять строки расчёта.')
    # Only a deliberate product/composition edit can remove its own old rows.
    if obsolete:
        estimate.lines.filter(pk__in=[line.pk for line in obsolete]).update(is_active=False)
    for line in estimate.lines.filter(is_active=True):
        lines.append({'name': line.name, 'quantity': line.quantity, 'nmck_unit': line.nmck_unit,
                      'group_key': line.group_key, 'group_name': line.group_name, 'requirements': line.requirements,
                      **{field + '_unit': getattr(line, field + '_unit') for field in COST_FIELDS}})
    from .services import calculation_group_quotes
    group_quotes = calculation_group_quotes(lines)
    for line in estimate.lines.filter(is_active=True):
        if line.group_key in group_quotes:
            line.requirements['card_edit']['nmck_known'] = True
            line.save(update_fields=['requirements'])
    _, summary = calculate_tender(lines, estimate.reduction_percent, estimate.russia_delivery, estimate.vat_rate_snapshot)
    estimate.summary_snapshot = {key: value if key == 'groups' else str(value) for key, value in summary.items()}
    estimate.summary_snapshot.update(is_incomplete=not saved or any(not l.requirements['card_edit']['known'] or not l.requirements['card_edit']['nmck_known'] for l in estimate.lines.filter(is_active=True)), conditions_fingerprint=conditions_fingerprint(tender.conditions))
    estimate.save(update_fields=['summary_snapshot'])
    return product_editor(tender)


def apply_working_products(tender, items, routes, *, finance_only=False):
    """Overlay card-managed goods on existing source presentation without changing evidence."""
    from .document_enrichment import characteristic_display
    from tender_selection.national_regime import annotation
    managed = list(tender.v2_commercial_items.filter(provenance__card_edit__isnull=False).prefetch_related('source_items', 'components'))
    if not managed:
        return items
    source_ids = {source.pk for good in managed for source in good.source_items.all()}
    good_ids = {good.pk for good in managed}
    by_source = {item['source_id']: index for index, item in enumerate(items) if item.get('source_id')}
    by_good = {item['commercial_id']: index for index, item in enumerate(items) if item.get('commercial_id')}
    from tender_selection.notification import parse_notification
    notice_items = parse_notification(tender.notification_raw or {}).get('items', [])
    result = [
        None if item.get('source_id') in source_ids or item.get('commercial_id') in good_ids else item
        for item in items
    ]
    for good in managed:
        if good.status != 'active':
            continue
        linked = list(good.source_items.all())
        source = linked[0] if len(linked) == 1 else None
        index = by_good.get(good.pk, by_source.get(source.pk if source else None))
        item = deepcopy(items[index]) if index is not None else {}
        if (item.get('name') or '').strip() != good.display_name.strip():
            item.pop('name_parts', None)
        item.update(commercial_id=good.pk, name=good.display_name, quantity=good.quantity, unit=good.unit,
                    components=[], components_detail=[])
        item['source_id'] = source.pk if source else None
        source_group = _source_group_context(tender, source, notice_items) if source else None
        if source_group and not item.get('group_key'):
            item.update(group_key=source_group['key'], parent_display_name=source_group['name'],
                        original_item=source_group['original'])
        # Working price is authoritative for the working display, not source evidence.
        price = _number(good.provenance['card_edit'].get('nmck'), optional=True)
        item.update(price=price, sum=price * good.quantity if price is not None and good.quantity is not None else None)
        if not finance_only:
            item.setdefault('national_regime', annotation())
            item['characteristics'] = [characteristic_display(row) for row in good.requirements.get('characteristics', [])]
            item['production_route'] = routes.get(source.pk) if source else None
        if good.structure != TenderCommercialItem.Structure.SIMPLE:
            for component in good.components.all():
                if component.status != 'active':
                    continue
                child = {'source_id': component.source_item_id, 'component_id': component.pk, 'name': component.name,
                         'quantity': component.effective_quantity, 'unit': component.unit,
                         'parent_display_name': good.display_name, 'finance_key': f'component-{component.pk}'}
                if not finance_only:
                    child.update(national_regime=annotation(),
                        tz_rows=[characteristic_display(row) for row in component.requirements.get('characteristics', [])],
                        production_route=routes.get(component.source_item_id))
                item['components_detail'].append(child)
        group_name = good.provenance['card_edit'].get('group', '')
        if group_name and (not source_group or group_name != source_group['name']):
            item.update(group_key='edit-' + signature(group_name)[:32], parent_display_name=group_name,
                        original_item={'name': group_name}, parent_group_edit=True)
        if index is not None and result[index] is None:
            result[index] = item
        else:
            result.append(item)
    return [item for item in result if item is not None]


@transaction.atomic
def save_route_prices(user, estimate, data):
    """Existing route controls may update route results, never manual or product inputs."""
    import json
    from .input_freshness import estimate_input_status
    if not user.is_superuser:
        raise PermissionDenied
    tender = Tender.objects.select_for_update().get(pk=estimate.tender_id)
    latest = tender.estimates.select_for_update().order_by('-updated_at', '-pk').first()
    if latest.pk != estimate.pk or estimate_input_status(estimate)['financial_state'] != 'current':
        raise ValueError('Расчёт изменился. Откройте карточку заново.')
    posted = json.loads(data.get('lines_json', '[]'))
    stored = {line.pk: line for line in estimate.lines.filter(is_active=True)}
    if not isinstance(posted, list) or len(posted) != len(stored) or {row.get('id') for row in posted} != set(stored):
        raise ValueError('Редактируйте перечень во вкладке «Товары».')
    updates = []
    for row in posted:
        line = stored[row['id']]
        if row.get('group_key', '') != line.group_key or row.get('group_name', '') != line.group_name:
            raise ValueError('Редактируйте группы во вкладке «Товары».')
        if row.get('name') != line.name or _number(row.get('quantity')) != line.quantity or _number(row.get('nmck_unit')) != line.nmck_unit:
            raise ValueError('Редактируйте перечень во вкладке «Товары».')
        requirements = row.get('requirements')
        if not isinstance(requirements, dict) or not isinstance(requirements.get('production'), dict):
            continue
        if requirements['production'] == line.requirements.get('production'):
            continue
        from .product_financials import _cost_complete
        production = requirements['production']
        totals = production.get('totals') or {}
        values = {field: _number(totals.get(field + '_unit'), optional=True) for field in COST_FIELDS}
        calculated = {'name': line.name, 'quantity': line.quantity, 'requirements': {'production': production},
                      **{field + '_unit': value or Decimal('0') for field, value in values.items()}}
        complete = all(value is not None for value in values.values()) and _cost_complete(calculated)
        automatic = {'values': {field: str(value) if value is not None else None for field, value in values.items()},
                     'known': complete, 'requirements': {'production': deepcopy(production)}}
        subject = line.component if line.component_id else line.commercial_item
        if subject is None:
            raise ValueError('У строки расчёта нет связи с товаром.')
        good = subject.commercial_item if line.component_id else subject
        from .models import ComponentRoutePlan
        plans = ComponentRoutePlan.objects.filter(commercial_item=good, component__status='active', scope='component')
        if line.component_id:
            plans = plans.filter(component_id=line.component_id)
        plan = plans.order_by('-pk').first()
        if plan and plan.metadata.get('manual_structure'):
            posted_steps = (production.get('route') or {}).get('processes') or []
            if [str(step.get('id')) for step in posted_steps] != [str(step.pk) for step in plan.current_steps()]:
                raise ValueError('Маршрут изменился. Откройте карточку заново.')
        updates.append((good, subject, _merge_automatic_route_price(subject, automatic, line.quantity)))
    for good, subject, update in updates:
        if not _update_existing_route_cost(user, tender, good, subject, update, allow_manual=True):
            raise ValueError('Не удалось обновить цену без изменения состава. Расчёт не изменён.')
    estimate.refresh_from_db()
    return estimate


def working_route_sources(tender, sources):
    """Present current working inputs to the existing router; source rows remain evidence."""
    owners = {}
    source_ids = [source.pk for source in sources]
    goods = tender.v2_commercial_items.filter(provenance__card_edit__isnull=False)
    if source_ids:
        goods = goods.filter(source_items__pk__in=source_ids)
    for good in goods.prefetch_related('source_items'):
        for source in good.source_items.all():
            owners.setdefault(source.pk, []).append(good)
    result = []
    for source in sources:
        goods = owners.get(source.pk, [])
        if not goods:
            result.append(source)
            continue
        active = [good for good in goods if good.status == 'active']
        if len(active) != 1:
            continue
        good = active[0]
        projected = deepcopy(source)
        projected.original_text, projected.quantity, projected.unit = good.display_name, good.quantity, good.unit
        projected.requirements = deepcopy(good.requirements)
        result.append(projected)
    return result


def component_route_source(component):
    source = deepcopy(component.source_item)
    if source is not None and component.commercial_item.provenance.get('card_edit'):
        source.original_text, source.quantity, source.unit = component.name, component.effective_quantity, component.unit
        source.requirements = deepcopy(component.requirements)
    return source


def working_route_snapshot_sources(tender, sources):
    source_ids = [source.pk for source in sources]
    result = {source.pk: source for source in working_route_sources(tender, sources)}
    components = CalculationComponent.objects.filter(commercial_item__tender=tender, commercial_item__status='active',
        commercial_item__provenance__card_edit__isnull=False, status='active')
    if source_ids:
        components = components.filter(source_item_id__in=source_ids)
    components = components.select_related('commercial_item', 'source_item')
    for component in components:
        source = component_route_source(component)
        if source is not None:
            result[source.pk] = source
    return list(result.values())


def _plain_route_price(route):
    """Keep one reusable automatic snapshot without recursive manual metadata."""
    return {'values': deepcopy(route.get('values') or {}), 'known': bool(route.get('known')), 'basis': route.get('basis'), 'requirements': deepcopy(route.get('requirements') or {})}


def _unknown_automatic_route(route):
    production = deepcopy((route.get('requirements') or {}).get('production') or {})
    production.update(costs=[], totals={}, manual_prices=[])
    production.pop('manual_plan_id', None)
    return {'values': {}, 'known': False, 'basis': route.get('basis'),
            'requirements': {'production': production} if production else {}}


def _automatic_route_price(route):
    automatic = route.get('automatic')
    if isinstance(automatic, dict):
        return _plain_route_price(automatic)
    production = (route.get('requirements') or {}).get('production') or {}
    # The rejected first implementation replaced the automatic snapshot. It
    # cannot be reconstructed from its manual total, so returning means unknown.
    if production.get('manual_plan_id'):
        return _unknown_automatic_route(route)
    return _plain_route_price(route)


def _storage_route_steps(steps):
    """Drop presentation-only prices before a route is written to JSONField."""
    stored = []
    for step in steps:
        stored.append({key: deepcopy(step[key]) for key in (
            'id', 'process_id', 'name', 'description', 'details', 'position', 'kind'
        ) if key in step})
    return stored


def _manual_price_state(route, plan, subject, quantity):
    manual = route.get('manual') or {}
    basis = component_basis(subject) if isinstance(subject, CalculationComponent) else input_basis(subject)
    if manual.get('plan_id') != plan.pk:
        return {}
    manual = deepcopy(manual)
    step_ids = {str(step.pk) for step in plan.current_steps()}
    from .services import _money
    manual['costs'] = [cost for cost in manual.get('costs', []) if str(cost['step_id']) in step_ids]
    for cost in manual['costs']:
        if cost.get('entry_mode') == 'unit':
            cost['amount_total'] = str(_money(Decimal(cost['entry_amount']) * quantity))
    manual.update(basis=basis, quantity=str(quantity.normalize()))
    return manual


def manual_step_prices(plan, subject, quantity):
    """Read only explicit overrides tied to the exact current plan and inputs."""
    route = ((subject.provenance or {}).get('card_edit') or {}).get('route_price') or {}
    manual = _manual_price_state(route, plan, subject, quantity)
    return {str(cost['step_id']): cost for cost in manual.get('costs', [])}


def _apply_manual_step_prices(automatic, manual, steps, quantity, history):
    from .routes import _totals_from_costs

    automatic = _plain_route_price(automatic)
    production = deepcopy((automatic.get('requirements') or {}).get('production') or {})
    overrides = {str(cost['step_id']): deepcopy(cost) for cost in manual.get('costs', [])}
    automatic_costs = {}
    for cost in production.get('costs', []):
        automatic_costs.setdefault(str(cost.get('step_id')), []).append(deepcopy(cost))
    costs = []
    for step in steps:
        key = str(step['id'])
        if key in overrides:
            costs.append({**overrides[key], 'process_name': step['name']})
        else:
            costs.extend(cost for cost in automatic_costs.get(key, []) if cost.get('amount_total') is not None)
    totals = _totals_from_costs(costs, quantity)
    required = {str(step['id']) for step in steps}
    priced = {str(cost.get('step_id')) for cost in costs if cost.get('amount_total') is not None}
    production.update(route={'processes': deepcopy(steps)}, costs=costs, totals=totals,
                      quantity=str(quantity.normalize()),
                      manual_plan_id=manual['plan_id'], manual_prices=list(overrides.values()))
    return {
        'values': {'material': totals['material_unit'], 'application': '0', 'logistics': '0'},
        'known': bool(required) and required.issubset(priced),
        'basis': manual['basis'],
        'requirements': {'production': production},
        'automatic': automatic,
        'manual': manual,
        'price_history': history,
    }


def _merge_automatic_route_price(subject, automatic, quantity):
    """Refresh the saved automatic result without replacing a valid override."""
    stored = deepcopy(((subject.provenance or {}).get('card_edit') or {}).get('route_price') or {})
    manual = stored.get('manual') or {}
    basis = component_basis(subject) if isinstance(subject, CalculationComponent) else input_basis(subject)
    steps = deepcopy((((automatic.get('requirements') or {}).get('production') or {}).get('route') or {}).get('processes') or [])
    step_ids = {str(step.get('id')) for step in steps}
    manual_ids = {str(cost.get('step_id')) for cost in manual.get('costs', [])}
    valid = bool(manual_ids and manual_ids.issubset(step_ids))
    if valid:
        from .services import _money
        manual = deepcopy(manual)
        manual.update(basis=basis, quantity=str(quantity.normalize()))
        for cost in manual['costs']:
            if cost.get('entry_mode') == 'unit':
                cost['amount_total'] = str(_money(Decimal(cost['entry_amount']) * quantity))
    if valid:
        return _apply_manual_step_prices(automatic, manual, steps, quantity, list(stored.get('price_history') or []))
    return {**automatic, 'price_history': list(stored.get('price_history') or [])}


def _restore_source_group_bindings(tender, lines):
    """Recover document-backed set membership, never guess or redistribute prices."""
    for line in lines:
        if not line.commercial_item_id or line.component_id or line.group_key:
            continue
        sources = list(line.commercial_item.source_items.all())
        if len(sources) != 1:
            continue
        group = _source_group_context(tender, sources[0])
        if not group:
            continue
        edit = (line.commercial_item.provenance or {}).get('card_edit') or {}
        if edit.get('group') not in (None, '', group['name']) or line.nmck_unit != 0:
            continue
        line.group_key = f"source-{group['key']}"
        line.group_name = group['name']
        line.requirements = {**line.requirements, 'source_item_id': sources[0].pk,
                             'source_group': group['quote']}
        line.save(update_fields=['group_key', 'group_name', 'requirements'])
    from .services import calculation_group_quotes
    quotes = calculation_group_quotes([{'group_key': line.group_key, 'quantity': line.quantity,
                                        'requirements': line.requirements} for line in lines])
    for line in lines:
        if line.group_key in quotes:
            edit = (line.requirements or {}).get('card_edit')
            if isinstance(edit, dict) and not edit.get('nmck_known'):
                edit['nmck_known'] = True
                line.save(update_fields=['requirements'])


def _update_existing_route_cost(user, tender, good, subject, update, *, allow_manual=False):
    """Price-only fast path: keep existing line identities and input snapshots."""
    if tender.status == Tender.DISMISSED:
        raise ValueError('Сначала верните тендер из архива.')
    estimate = tender.estimates.select_for_update().order_by('-updated_at', '-pk').first()
    if estimate is None:
        return None
    if estimate.status == TenderEstimate.Status.FINALIZED:
        raise ValueError('Расчёт зафиксирован. Изменение рабочего состава требует отдельного решения.')
    lines = list(estimate.lines.filter(is_active=True).select_for_update(of=('self',)).select_related('commercial_item').prefetch_related('commercial_item__source_items'))
    simple = subject == good
    matches = [line for line in lines if (
        line.commercial_item_id == good.pk and not line.component_id if simple
        else line.component_id == subject.pk)]
    if len(matches) != 1:
        return None
    line = matches[0]
    basis = input_basis(good)
    edit = (line.requirements or {}).get('card_edit') or {}
    provenance = deepcopy(subject.provenance or {})
    subject_edit = provenance.get('card_edit') or {}
    quantity = good.quantity if simple else subject.effective_quantity
    if quantity != line.quantity or (line.requirements.get('source_unit') and
            line.requirements['source_unit'].strip().casefold() != subject.unit.strip().casefold()):
        return None
    if not allow_manual and (edit.get('mode') == 'manual' or subject_edit.get('mode') == 'manual'):
        return None
    _restore_source_group_bindings(tender, lines)
    update = _remember_price_batch({**update, 'basis': basis if simple else component_basis(subject)}, quantity, subject.unit)
    subject_edit.update(route_price=update, mode='route')
    subject_edit.setdefault('nmck', '' if line.group_key else str(line.nmck_unit))
    provenance['card_edit'] = subject_edit
    subject.provenance = provenance
    subject.save(update_fields=['provenance'])
    requirements = deepcopy(line.requirements)
    production = (update.get('requirements') or {}).get('production')
    if production:
        requirements['production'] = deepcopy(production)
    else:
        requirements.pop('production', None)
    line_edit = deepcopy(requirements.get('card_edit') or {})
    line_edit.update(
        mode='route',
        known=bool(update.get('known') and good.quantity is not None
                   and (simple or subject.parent_id is None)),
        route_known=bool(update.get('known')))
    requirements['card_edit'] = line_edit
    line.requirements = requirements
    for field in COST_FIELDS:
        setattr(line, field + '_unit', _number(update['values'].get(field), optional=True) or Decimal('0'))
    line.save(update_fields=['requirements', *[field + '_unit' for field in COST_FIELDS]])
    # Reload the changed line to use the same stored decimal precision as the
    # full writer. The shared calculator handles exact batch costs and groups.
    line.refresh_from_db()
    inputs = _route_save_inputs(lines)
    calculated, summary = calculate_tender(inputs, estimate.reduction_percent,
                                 estimate.russia_delivery, estimate.vat_rate_snapshot)
    previous = estimate.summary_snapshot or {}
    estimate.summary_snapshot = {**previous, **{
        key: value if key == 'groups' else str(value) for key, value in summary.items()}}
    if 'groups' not in summary:
        estimate.summary_snapshot.pop('groups', None)
    completeness = [
        (row.requirements or {}).get('card_edit')
        for row in lines
    ]
    if lines and all(isinstance(item, dict) and 'known' in item and 'nmck_known' in item
                     for item in completeness):
        estimate.summary_snapshot['is_incomplete'] = any(
            not item['known'] or not item['nmck_known'] for item in completeness)
    else:
        estimate.summary_snapshot['is_incomplete'] = previous.get('is_incomplete', True)
    # Keep the original conditions fingerprint: a price edit cannot certify
    # changed requirements or conditions.
    estimate.save(update_fields=['summary_snapshot', 'updated_at'])
    return _route_save_payload(user, tender, estimate, line, inputs, calculated, summary)


def _route_save_inputs(lines):
    return [{'id': row.pk, 'commercial_item_id': row.commercial_item_id,
             'component_id': row.component_id, 'name': row.name,
             'quantity': row.quantity, 'nmck_unit': row.nmck_unit,
             'group_key': row.group_key, 'group_name': row.group_name,
             'requirements': row.requirements,
             **{field + '_unit': getattr(row, field + '_unit') for field in COST_FIELDS}}
            for row in lines]


def _route_save_payload(user, tender, estimate, line, inputs, calculated, summary):
    from .estimate_actions import economy_revision
    from .product_financials import compact_financial_preview, route_save_financial_preview
    from .input_freshness import estimate_input_status
    def decimal_text(value):
        return None if value is None else str(value)
    from .services import actual_sale_price
    display_calculated, display_summary = calculated, summary
    if actual_sale_price(tender) is not None:
        display_calculated, display_summary = calculate_tender(
            inputs, estimate.reduction_percent, estimate.russia_delivery, estimate.vat_rate_snapshot,
            offer_total=actual_sale_price(tender))
    freshness = estimate_input_status(estimate, financial_only=True)['financial_state']
    # Grouped and stale displays need the shared exact presenter. Do not first
    # render a discarded compact economy or ask the browser for a second GET.
    keys = [(row.get('component_id'), (row.get('requirements') or {}).get('source_item_id') or row.get('commercial_item_id')) for row in inputs]
    if freshness in ('stale', 'unknown') or not inputs or any(row.get('group_key') for row in inputs) or len(set(keys)) != len(keys) or any(not any(key) for key in keys):
        compact = route_save_financial_preview(user, tender, estimate, inputs, display_calculated, display_summary, freshness)
    else:
        compact = compact_financial_preview(user, tender, estimate, inputs, display_calculated, display_summary,
            freshness, tender.max_price, estimate.reduction_percent, estimate.russia_delivery, estimate.vat_rate_snapshot)
        if compact['full_refresh_required']:
            compact = route_save_financial_preview(user, tender, estimate, inputs, display_calculated, display_summary, freshness)
    production = (line.requirements.get('production') or {})
    route_steps = production.get('route', {}).get('processes') or []
    route_totals = {}
    for cost in production.get('costs') or []:
        if cost.get('amount_total') is not None:
            step_key = str(cost.get('step_id'))
            route_totals[step_key] = route_totals.get(step_key, Decimal('0')) + Decimal(str(cost['amount_total']))
    manual_ids = {str(cost.get('step_id')) for cost in production.get('manual_prices') or []}
    route_payload = [{
        'id': str(step['id']),
        'total': decimal_text(route_totals.get(str(step['id']))),
        'unit': decimal_text(route_totals[str(step['id'])] / line.quantity)
                if str(step['id']) in route_totals and line.quantity else None,
        'manual': str(step['id']) in manual_ids,
    } for step in route_steps]
    source_id = (line.requirements or {}).get('source_item_id')
    finance_key = (f'component-{line.component_id}' if line.component_id else
                   f'source-{source_id}' if source_id else f'commercial-{line.commercial_item_id}')
    product_finance = next((row['finance'] for row in compact['lines']
                            if row['finance_key'] == finance_key), {})
    product_payload = {
        'finance_key': finance_key, 'source_id': source_id,
        'finance': product_finance, 'route_steps': route_payload,
    }
    summary_payload = {key: decimal_text(value) for key, value in display_summary.items() if key != 'groups'}
    return {
        'summary': summary_payload,
        'product': product_payload,
        'lines': compact['lines'],
        'total': compact['total'],
        'display': compact['economy'],
        'full_refresh_required': False,
        'estimate_id': estimate.pk,
        'revision': economy_revision(estimate),
    }


@transaction.atomic
def save_manual_step(user, tender_id, source_id, plan_id, step_id, mode, amount, *, action='set'):
    if not user.is_superuser:
        raise PermissionDenied
    tender = Tender.objects.select_for_update().get(pk=tender_id)
    from .calculation_v2_pipeline import source_route_snapshots
    from .models import ComponentRoutePlan
    source = TenderSourceItem.objects.filter(tender=tender, pk=source_id).select_related('parent', 'supersedes').first()
    if source is None:
        raise ValueError('Исходная позиция не найдена. Обновите карточку.')
    snapshot = source_route_snapshots(tender, sources=[source]).get(source_id) or {}
    if not snapshot.get('steps') or snapshot.get('plan_id') != plan_id:
        raise ValueError('Маршрут изменился или не согласован. Обновите карточку.')
    plan = ComponentRoutePlan.objects.select_for_update(of=('self',)).select_related('commercial_item', 'component').filter(pk=plan_id).first()
    if plan is None:
        raise ValueError('Маршрут изменился или удалён. Обновите карточку.')
    good = plan.commercial_item
    if good.status != 'active' or not plan.component_id or plan.component.status != 'active':
        raise ValueError('Товар или компонент не принят.')
    subject = good if good.structure == TenderCommercialItem.Structure.SIMPLE else plan.component
    quantity = good.quantity if subject == good else subject.effective_quantity
    if quantity is None or quantity <= 0:
        raise ValueError('Неизвестно количество товара.')
    snapshot_steps = snapshot['steps']
    if step_id not in {step['id'] for step in snapshot_steps} or mode not in ('unit', 'total') or action not in ('set', 'automatic'):
        raise ValueError('Некорректный этап или способ ввода.')
    if action == 'set' and isinstance(amount, str):
        # The price field accepts grouped amounts; normalize them before Decimal validation.
        amount = ''.join(amount.split())
    value = _number(amount) if action == 'set' else None
    if value is not None and value != value.quantize(Decimal('0.01')):
        raise ValueError('Укажите цену с точностью до копейки.')
    from .services import _money
    route = deepcopy(((subject.provenance or {}).get('card_edit') or {}).get('route_price') or {})
    automatic = _automatic_route_price(route)
    automatic_steps = deepcopy(((((automatic.get('requirements') or {}).get('production') or {}).get('route') or {}).get('processes') or []))
    snapshot_ids = [str(step['id']) for step in snapshot_steps]
    steps = _storage_route_steps(automatic_steps if [str(step.get('id')) for step in automatic_steps] == snapshot_ids else snapshot_steps)
    manual = _manual_price_state(route, plan, subject, quantity)
    if not manual:
        basis = component_basis(subject) if isinstance(subject, CalculationComponent) else input_basis(subject)
        manual = {'plan_id': plan.pk, 'basis': basis, 'quantity': str(quantity.normalize()), 'costs': []}
    costs = {str(cost['step_id']): cost for cost in manual.get('costs', [])}
    previous = costs.get(str(step_id))
    now = timezone.now()
    if action == 'automatic':
        if previous is None:
            raise ValueError('Для этого этапа уже используется автоматическая цена.')
        costs.pop(str(step_id))
    else:
        total = _money(value * quantity if mode == 'unit' else value)
        costs[str(step_id)] = {'step_id': step_id, 'amount_total': str(total), 'source': 'Ручной ввод',
            'entry_mode': mode, 'entry_amount': str(value), 'actor_id': user.pk,
            'actor_name': user.get_full_name() or user.get_username(), 'at': now.isoformat(),
            'at_label': timezone.localtime(now).strftime('%d.%m.%Y %H:%M')}
    manual['costs'] = [costs[str(step['id'])] for step in steps if str(step['id']) in costs]
    history = list(route.get('price_history') or [])
    history.append({'step_id': step_id, 'action': action, 'actor_id': user.pk,
                    'actor_name': user.get_full_name() or user.get_username(), 'at': now.isoformat(),
                    'previous': deepcopy(previous), 'current': deepcopy(costs.get(str(step_id)))})
    if costs:
        update = _apply_manual_step_prices(automatic, manual, steps, quantity, history)
    else:
        update = {**automatic, 'price_history': history}
    key = f'good-{good.pk}' if subject == good else f'component-{subject.pk}'
    from django.core.serializers.json import DjangoJSONEncoder
    import json
    update = json.loads(json.dumps(update, cls=DjangoJSONEncoder))
    fast = _update_existing_route_cost(user, tender, good, subject, update, allow_manual=True)
    if fast:
        return fast
    if tender.estimates.exists():
        raise ValueError('Не удалось обновить цену этапа без пересоздания расчёта. Данные не изменены.')
    editor = save_products(user, tender_id, product_editor(tender), route_updates={key: update}, route_only=True)
    estimate = tender.estimates.order_by('-updated_at', '-pk').get()
    lines = list(estimate.lines.filter(is_active=True))
    line = next((row for row in lines if (row.commercial_item_id == good.pk and not row.component_id
                 if subject == good else row.component_id == subject.pk)), None)
    if line is None:
        raise ValueError('Не удалось связать сохранённую цену с товаром.')
    inputs = _route_save_inputs(lines)
    calculated, summary = calculate_tender(inputs, estimate.reduction_percent, estimate.russia_delivery, estimate.vat_rate_snapshot)
    payload = _route_save_payload(user, tender, estimate, line, inputs, calculated, summary)
    payload['editor'] = {key: editor[key] for key in ('items', 'revision')}
    return payload


@transaction.atomic
def reconcile_working_route_prices(plan, component, *, actor=None):
    """Keep existing step identities and update saved prices after a route rebuild."""
    from .models import TenderEstimate
    good = component.commercial_item
    subject = good if good.structure == TenderCommercialItem.Structure.SIMPLE else component
    stored = deepcopy(((subject.provenance or {}).get('card_edit') or {}).get('route_price') or {})
    if not stored:
        if actor is None:
            return
        estimate = good.tender.estimates.order_by('-updated_at', '-pk').first()
        if estimate is None:
            return
        matches = estimate.lines.filter(is_active=True, commercial_item=good, component__isnull=True) if subject == good else estimate.lines.filter(is_active=True, component=component)
        line = matches.first()
        if line is None:
            return
        stored = {'values': {}, 'known': False, 'requirements': deepcopy(line.requirements)}
    quantity = good.quantity if subject == good else component.effective_quantity
    if quantity is None or quantity <= 0:
        return
    steps = [{'id': step.pk, 'process_id': step.process_id, 'name': step.process.name,
              'description': step.process.description, 'details': step.details, 'position': step.position}
             for step in plan.current_steps()]
    ids = {str(step['id']) for step in steps}
    automatic = _automatic_route_price(stored)
    production = deepcopy((automatic.get('requirements') or {}).get('production') or {})
    old_costs = production.get('costs', [])
    old_manual = (stored.get('manual') or {}).get('costs', [])
    lost = [cost for cost in [*old_costs, *old_manual] if str(cost.get('step_id')) not in ids]
    production['costs'] = [cost for cost in old_costs if str(cost.get('step_id')) in ids]
    for key in ('production_steps', 'catalog_selection', 'catalog_steps'):
        if isinstance(production.get(key), dict):
            production[key] = {k:v for k,v in production[key].items() if str(k) in ids}
    production['route'] = {'processes': steps}
    from .routes import _totals_from_costs
    totals = _totals_from_costs(production['costs'], quantity)
    production['totals'] = totals
    automatic.update(values={'material': totals['material_unit'], 'application': '0', 'logistics': '0'},
                     known=bool(ids) and ids.issubset({str(c.get('step_id')) for c in production['costs'] if c.get('amount_total') is not None}),
                     basis=component_basis(subject) if subject != good else input_basis(good),
                     requirements={'production': production})
    history = list(stored.get('price_history') or [])
    if lost:
        history.append({'action': 'route_removed_steps', 'previous': lost, 'at': timezone.now().isoformat()})
    manual = _manual_price_state(stored, plan, subject, quantity)
    update = _apply_manual_step_prices(automatic, manual, steps, quantity, history) if manual.get('costs') else {**automatic, 'price_history': history}
    tender = Tender.objects.select_for_update().get(pk=good.tender_id)
    estimate = tender.estimates.select_for_update().order_by('-updated_at', '-pk').first()
    executor = actor or (estimate.owner if estimate and estimate.owner_id else None)
    if estimate and estimate.status != TenderEstimate.Status.FINALIZED and executor and executor.is_superuser:
        matches = estimate.lines.filter(is_active=True, commercial_item=good, component__isnull=True) if subject == good else estimate.lines.filter(is_active=True, component=component)
        line = matches.first()
        if line and (subject.provenance.get('card_edit') or {}).get('mode') != 'manual' and (line.requirements.get('card_edit') or {}).get('mode') != 'manual':
            result = _update_existing_route_cost(executor, tender, good, subject, update)
            if not result:
                raise ValueError('Не удалось обновить цену маршрута без изменения расчёта.')
            return result
    # No price-bearing line or whole-product manual cost: refresh the route
    # itself, without touching the other financial rows.
    if actor is not None and not (subject.provenance or {}).get('card_edit'):
        return
    subject.provenance['card_edit']['route_price'] = _remember_price_batch(update, quantity, subject.unit)
    subject.save(update_fields=['provenance'])



@transaction.atomic
def reconcile_route_steps(plan, process_ids, *, step_ids=None):
    """Reconcile the same working plan; preserve identities and historical references.

    Automatic routing only matches unambiguous process occurrences. The manual
    editor supplies exact step IDs. A changed process is a different operation,
    not a rename of the old operation and its accepted price.
    """
    from .models import ComponentOperationStep
    previous = list(plan.steps.select_for_update().exclude(
        status=ComponentOperationStep.SUPERSEDED).order_by('position', 'pk'))
    existing = {step.pk: step for step in previous}
    process_ids = list(process_ids)
    if step_ids is None:
        if process_ids == [step.process_id for step in previous]:
            return
        by_process = {}
        for step in previous:
            by_process.setdefault(step.process_id, []).append(step.pk)
        if any(len(ids) > 1 or process_ids.count(process_id) > 1
               for process_id, ids in by_process.items() if process_id in process_ids):
            raise ValueError('Неоднозначное соответствие повторяющихся этапов. Уточните маршрут вручную.')
        step_ids = [by_process.get(process_id, [None])[0] for process_id in process_ids]
    else:
        step_ids = list(step_ids)
    if len(step_ids) != len(process_ids):
        raise ValueError('Некорректная структура маршрута.')
    supplied = [pk for pk in step_ids if pk is not None]
    if len(set(supplied)) != len(supplied) or not set(supplied).issubset(existing):
        raise ValueError('Некорректный этап маршрута.')
    keep = {pk for pk, process_id in zip(step_ids, process_ids)
            if pk is not None and existing[pk].process_id == process_id}
    removed = set(existing) - keep
    if plan.steps.filter(pk__in=removed, checkpoints__isnull=False).exists():
        raise ValueError('Этап уже используется в исполнении.')
    # Historical positions may overlap working positions; only the latter are unique.
    plan.steps.filter(pk__in=removed).update(status=ComponentOperationStep.SUPERSEDED)
    offset = max((step.position for step in previous), default=0) + len(process_ids) + 1
    for pk in keep:
        ComponentOperationStep.objects.filter(pk=pk).update(position=existing[pk].position + offset)
    for position, (pk, process_id) in enumerate(zip(step_ids, process_ids), 1):
        if pk in keep:
            ComponentOperationStep.objects.filter(pk=pk).update(position=position)
        else:
            ComponentOperationStep.objects.create(route_plan=plan, process_id=process_id, position=position)
    # A caller may have selected this plan with prefetched steps.
    getattr(plan, '_prefetched_objects_cache', {}).pop('steps', None)


@transaction.atomic
def save_route_structure(user, tender_id, source_id, plan_id, revision, steps):
    """Save one confirmed working route; no provider calls or new lessons."""
    from .models import (ComponentRoutePlan, ProcessDefinition,
                         TenderComputeJob, OwnerInteraction, OwnerFeedbackEvent)
    from .calculation_v2_pipeline import source_route_snapshots
    if not user.is_superuser:
        raise PermissionDenied
    tender = Tender.objects.select_for_update().filter(pk=tender_id).first()
    if tender is None or tender.status == Tender.DISMISSED:
        raise ValueError('Тендер недоступен для редактирования.')
    estimate = tender.estimates.select_for_update().order_by('-updated_at', '-pk').first()
    if estimate and estimate.status == TenderEstimate.Status.FINALIZED:
        raise ValueError('Расчёт зафиксирован.')
    if TenderComputeJob.objects.filter(tender=tender, version__startswith='v2',
            status__in=['queued', 'preparing_input', 'running', 'routing', 'preparing']).exists():
        raise ValueError('Дождитесь завершения обработки тендера.')
    source = TenderSourceItem.objects.filter(tender=tender, pk=source_id).first()
    if source is None:
        raise ValueError('Товар не найден.')
    snapshot = source_route_snapshots(tender, sources=[source]).get(source_id) or {}
    if snapshot.get('plan_id') != plan_id:
        raise ValueError('Маршрут изменился. Откройте редактор заново.')
    plan = ComponentRoutePlan.objects.select_for_update(of=('self',)).select_related(
        'commercial_item', 'component').filter(pk=plan_id, commercial_item__tender=tender,
        commercial_item__status='active', component__status='active', scope='component').first()
    if plan is None:
        raise ValueError('Рабочий маршрут недоступен.')
    previous = plan.current_steps()
    if not previous or revision != [step.pk for step in previous]:
        raise ValueError('Маршрут изменился. Откройте редактор заново.')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError('В маршруте должен быть от 1 до 12 этапов.')
    existing = {step.pk: step for step in previous}
    seen = set()
    desired = []
    for row in steps:
        if not isinstance(row, dict) or type(row.get('process_id')) is not int:
            raise ValueError('Выберите этап из справочника.')
        step_id = row.get('id')
        if step_id is not None:
            if type(step_id) is not int or step_id not in existing or step_id in seen:
                raise ValueError('Некорректный этап маршрута.')
            seen.add(step_id)
        desired.append((step_id, row['process_id']))
    if desired == [(step.pk, step.process_id) for step in previous]:
        return {'route': snapshot, 'economy': None, 'changed': False}
    needed = {process_id for step_id, process_id in desired
              if step_id is None or existing[step_id].process_id != process_id}
    if set(ProcessDefinition.objects.filter(pk__in=needed, is_active=True).values_list('pk', flat=True)) != needed:
        raise ValueError('Выберите активный этап из справочника.')
    before = _storage_route_steps(snapshot['steps'])
    reconcile_route_steps(plan, [process_id for _, process_id in desired],
                          step_ids=[step_id for step_id, _ in desired])
    plan.metadata = {**plan.metadata, 'manual_structure': True}
    plan.save(update_fields=['metadata', 'updated_at'])
    economy = reconcile_working_route_prices(plan, plan.component, actor=user)
    after_snapshot = source_route_snapshots(tender, sources=[source])[source_id]
    interaction = OwnerInteraction.objects.create(
        tender=tender, source_item=source, status='route_observed', engine_key='manual_route',
        question='Ручная корректировка маршрута',
        context={'component_id': plan.component_id, 'commercial_item_id': plan.commercial_item_id,
                 'plan_id': plan.pk, 'learning_status': 'pending'})
    OwnerFeedbackEvent.objects.create(interaction=interaction, actor=user, scope='current_tender',
        payload={'kind': 'route_structure_changed', 'before': before,
                 'after': _storage_route_steps(after_snapshot['steps']),
                 'product': plan.component.name, 'requirements': deepcopy(plan.component.requirements)})
    return {'route': after_snapshot, 'economy': economy, 'changed': True}
