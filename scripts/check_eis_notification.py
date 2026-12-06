"""Read-only TEST proof of EIS notice, regional discovery, document and result paths."""
import datetime
import io
import json
import os
import time
import uuid
import zipfile
from urllib.request import Request, urlopen
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')
django.setup()

from django.db import connection, transaction
from tender_selection import eis_docs, eis_source
from tender_selection.models import Tender
from tender_selection.notification import parse_notification
from tender_selection import protocols
from tender_selection.documents import DocumentError, fetch_document, extract_preview


def local_name(node):
    return node.tag.rsplit('}', 1)[-1]


def inspect_regional_archive(tender, document_type):
    started = time.monotonic()
    if not tender.region or not tender.published_at:
        return {'error': 'В сохранённой карточке нет региона или даты публикации'}
    published_day = tender.published_at.date().isoformat()
    body = f'''<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
        xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
      <soapenv:Header><individualPerson_token>{eis_docs.token()}</individualPerson_token></soapenv:Header>
      <soapenv:Body><ws:getDocsByOrgRegionRequest>
        <index><id>{uuid.uuid4()}</id><createDateTime>{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')}</createDateTime><mode>PROD</mode></index>
        <selectionParams><orgRegion>{tender.region:02d}</orgRegion><subsystemType>PRIZ</subsystemType>
          <documentType44>{document_type}</documentType44><periodInfo><exactDate>{published_day}</exactDate></periodInfo>
        </selectionParams>
      </ws:getDocsByOrgRegionRequest></soapenv:Body>
    </soapenv:Envelope>'''.encode()
    request = Request(eis_docs.SOAP_URL, data=body, headers={'Content-Type': 'text/xml; charset=utf-8'})
    with urlopen(request, timeout=eis_docs.REQUEST_TIMEOUT) as response:
        root = ET.fromstring(response.read())
    errors = [{local_name(child): child.text for child in node}
              for node in root.iter() if local_name(node) == 'errorInfo']
    urls = [node.text.strip() for node in root.iter()
            if local_name(node) == 'archiveUrl' and node.text and node.text.strip()]
    report = {'region': tender.region, 'date': published_day, 'type': document_type,
              'archive_count': len(urls), 'errors': errors, 'xml_files': 0,
              'notices': 0, 'archive_bytes': 0, 'known_number_found': False, 'fields_present': {}}
    for url in urls:
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not (parsed.hostname or '').endswith('.zakupki.gov.ru'):
            raise ValueError('ЕИС вернул архив вне доверенного домена')
        data = eis_docs.download_archive(url)
        report['archive_bytes'] += len(data)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                if not info.filename.lower().endswith('.xml'):
                    continue
                report['xml_files'] += 1
                xml = ET.fromstring(archive.read(info))
                for node in xml.iter():
                    if local_name(node) != document_type:
                        continue
                    common = next((child for child in node if local_name(child) == 'commonInfo'), None)
                    if common is None:
                        continue
                    fields = {local_name(child): child.text for child in common}
                    report['notices'] += 1
                    if fields.get('purchaseNumber') == number:
                        report['known_number_found'] = True
                        mass_card = parse_notification({
                            'doc_type': document_type, 'source': eis_source._object(node),
                        })
                        report['fields_present'] = {
                            'number': True,
                            'title': bool(mass_card.get('title')),
                            'price': bool((mass_card.get('money') or {}).get('max_price')),
                            'deadline': bool((mass_card.get('dates') or {}).get('collect_end')),
                            'customer': bool((mass_card.get('customer') or {}).get('name')),
                        }
    report['elapsed_seconds'] = round(time.monotonic() - started, 2)
    return report

number = os.environ['INSPECT_TENDER_NUMBER']
if len(number) != 19 or not number.isascii() or not number.isdigit():
    raise ValueError('Expected one purchase number')
if connection.vendor != 'postgresql':
    raise RuntimeError('TEST inspection requires PostgreSQL read-only transaction')

with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
    tender = Tender.objects.get(purchase_number=number)
    report = {'number': number, 'token_configured': bool(eis_docs.token()),
              'saved_notice': bool(tender.notification_raw),
              'saved_error': eis_docs._redact(tender.notification_error or '')}
    try:
        payload = eis_source.notification(number)
        card = parse_notification(payload)
        report.update(direct_eis='ok', document_type=payload.get('doc_type'),
                      items=len(card.get('items') or []),
                      documents=len(card.get('documents') or []),
              customer_present=bool((card.get('customer') or {}).get('name')),
              intake_fields={key: bool(value) for key, value in {
                  'number': (payload.get('source') or {}).get('commonInfo', {}).get('purchaseNumber'),
                  'title': card.get('title'),
                  'price': (card.get('money') or {}).get('max_price'),
                  'deadline': (card.get('dates') or {}).get('collect_end'),
                  'customer': (card.get('customer') or {}).get('name'),
              }.items()})
        if card.get('documents'):
            try:
                packages = [eis_docs.download_archive(url) for url in eis_docs.fetch_archive_urls(number)]
                files = {}
                for package in packages:
                    files.update(eis_docs.list_archive_files(package))
                normalized = {eis_docs._normalize(path.rsplit('/', 1)[-1]): len(data)
                              for path, data in files.items()}
                matches = [normalized[eis_docs._normalize(doc['name'])]
                           for doc in card['documents'] if eis_docs._normalize(doc['name']) in normalized]
                report['document_read'] = {'declared': len(card['documents']),
                                           'files_in_archive': len(files),
                                           'matched': len(matches),
                                           'nonempty_matches': sum(size > 0 for size in matches)}
                try:
                    direct_data = fetch_document(card['documents'][0]['url'], timeout=12)
                    report['document_read']['public_file_bytes'] = len(direct_data)
                    preview = extract_preview(direct_data, card['documents'][0]['name'])
                    report['document_read']['preview'] = {
                        'kind': preview.get('kind'), 'html_chars': len(preview.get('html') or ''),
                        'error': preview.get('error'),
                    }
                except DocumentError as exc:
                    report['document_read']['public_file_error'] = str(exc)
            except eis_docs.EisDocsError as exc:
                report['document_read'] = {'error': eis_docs._redact(str(exc))}
        try:
            report['regional_archive'] = inspect_regional_archive(tender, payload['doc_type'])
        except Exception as exc:
            report['regional_archive'] = {'error': eis_docs._redact(str(exc)),
                                          'kind': type(exc).__name__}
    except eis_docs.EisDocsError as exc:
        report.update(direct_eis='error', error=eis_docs._redact(str(exc)))
        if 'за пределами доверенного домена' in str(exc):
            report['archive_locations'] = [
                {'scheme': urlsplit(url).scheme, 'host': urlsplit(url).hostname}
                for url in eis_docs.fetch_archive_urls(number)
            ]
    try:
        candidate = (Tender.objects.filter(law='fz44').exclude(protocol={}).exclude(eis_url='')
                     .order_by('-protocol_checked_at').first())
        if candidate:
            current = protocols.fetch_protocol(candidate.eis_url)
            report['results'] = {'number': candidate.purchase_number,
                                 'saved_participants': len((candidate.protocol or {}).get('participants') or []),
                                 'live_participants': len((current or {}).get('participants') or []),
                                 'live_protocol_found': bool(current)}
            try:
                result_records = eis_source.records_for(candidate.purchase_number)
                report['results']['xml_types'] = sorted({r['doc_type'] for r in result_records})
                result_docs = [r for r in result_records if 'protocol' in r['doc_type'].lower()]
                if result_docs:
                    protocol_source = result_docs[-1]['source']
                    applications = ((protocol_source.get('protocolInfo') or {})
                                    .get('applicationsInfo') or {}).get('applicationInfo') or []
                    if isinstance(applications, dict):
                        applications = [applications]
                    report['results']['xml_applications'] = len(applications)
                    report['results']['xml_prices_present'] = sum(
                        bool(row.get('finalPrice')) for row in applications if isinstance(row, dict))
                    report['results']['xml_application_fields'] = sorted(
                        applications[0].keys()) if applications and isinstance(applications[0], dict) else []
                    if applications and isinstance(applications[0], dict):
                        report['results']['xml_application_subfields'] = {
                            name: sorted((applications[0].get(name) or {}).keys())
                            for name in ('commonInfo', 'admittedInfo')
                            if isinstance(applications[0].get(name), dict)}
                    report['results']['placement_fields'] = sorted({key
                        for record in result_records if record['doc_type'] == 'fcsPlacementResult'
                        for key in record['source']})
                    paths = []
                    def walk(value, path=''):
                        if isinstance(value, dict):
                            for key, child in value.items():
                                child_path = f'{path}.{key}' if path else key
                                if any(word in key.lower() for word in
                                       ('application', 'participant', 'price', 'rank', 'winner', 'supplier', 'place')):
                                    paths.append(child_path)
                                walk(child, child_path)
                        elif isinstance(value, list) and value:
                            walk(value[0], path + '[]')
                    walk(protocol_source)
                    report['results']['xml_result_fields'] = paths[:70]
                placements = [r['source'] for r in result_records if r['doc_type'] == 'fcsPlacementResult']
                if placements:
                    placement = placements[-1]
                    report['results']['placement_applications_type'] = type(placement.get('applications')).__name__
                    report['results']['placement_applications_keys'] = (
                        sorted(placement['applications'].keys())
                        if isinstance(placement.get('applications'), dict) else [])
                    placement_apps = ((placement.get('applications') or {}).get('application') or [])
                    if isinstance(placement_apps, dict):
                        placement_apps = [placement_apps]
                    report['results']['placement_application_count'] = len(placement_apps)
                    report['results']['placement_application_fields'] = (
                        sorted(placement_apps[0].keys())
                        if placement_apps and isinstance(placement_apps[0], dict) else [])
                    report['results']['placement_result_type'] = type(placement.get('result')).__name__
                    report['results']['placement_result_keys'] = (
                        sorted(placement['result'].keys())
                        if isinstance(placement.get('result'), dict) else [])
            except eis_docs.EisDocsError as exc:
                report['results']['xml_error'] = eis_docs._redact(str(exc))
        else:
            report['results'] = {'error': 'На TEST нет сохранённого итогового протокола 44-ФЗ'}
    except protocols.ProtocolError as exc:
        report['results'] = {'error': str(exc)}
    print(json.dumps(report, ensure_ascii=False, default=str))
