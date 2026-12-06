"""Bounded read-only TEST probe of EIS regional archive sizes and request cadence."""
import datetime as dt
import io
import json
import os
import time
import uuid
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')
django.setup()

from django.db import connection, transaction
from tender_selection import eis_docs
from tender_selection.models import FilterSettings

DOCUMENT_TYPE = 'epNotificationEF2020'
DAY = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)


def name(node):
    return node.tag.rsplit('}', 1)[-1]


def request_region(region, day=DAY):
    body = f'''<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
        xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
      <soapenv:Header><individualPerson_token>{eis_docs.token()}</individualPerson_token></soapenv:Header>
      <soapenv:Body><ws:getDocsByOrgRegionRequest>
        <index><id>{uuid.uuid4()}</id><createDateTime>{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')}</createDateTime><mode>PROD</mode></index>
        <selectionParams><orgRegion>{region:02d}</orgRegion><subsystemType>PRIZ</subsystemType>
          <documentType44>{DOCUMENT_TYPE}</documentType44><periodInfo><exactDate>{day.isoformat()}</exactDate></periodInfo>
        </selectionParams>
      </ws:getDocsByOrgRegionRequest></soapenv:Body>
    </soapenv:Envelope>'''.encode()
    started = time.monotonic()
    try:
        with urlopen(Request(eis_docs.SOAP_URL, data=body,
                             headers={'Content-Type': 'text/xml; charset=utf-8'}),
                     timeout=eis_docs.REQUEST_TIMEOUT) as response:
            root = ET.fromstring(response.read())
    except Exception as exc:
        return {'region': region, 'seconds': round(time.monotonic()-started, 3),
                'error': type(exc).__name__, 'http_code': getattr(exc, 'code', None)}
    errors = [{name(child): eis_docs._redact((child.text or '')[:150]) for child in node}
              for node in root.iter() if name(node) == 'errorInfo']
    urls = [node.text.strip() for node in root.iter()
            if name(node) == 'archiveUrl' and node.text and node.text.strip()]
    return {'region': region, 'seconds': round(time.monotonic()-started, 3),
            'errors': errors, 'archive_count': len(urls), 'urls': urls}


def inspect_size(region):
    result = request_region(region)
    urls = result.pop('urls', [])
    result.update(archive_bytes=0, xml_files=0, notices=0, unique_numbers=0)
    numbers = set()
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme != 'https' or not (parts.hostname or '').endswith('.zakupki.gov.ru'):
            result['error'] = 'untrusted_archive_host'
            break
        try:
            data = eis_docs.download_archive(url)
            result['archive_bytes'] += len(data)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for info in archive.infolist():
                    if not info.filename.lower().endswith('.xml'):
                        continue
                    result['xml_files'] += 1
                    root = ET.fromstring(archive.read(info))
                    for node in root.iter():
                        if name(node) != DOCUMENT_TYPE:
                            continue
                        common = next((child for child in node if name(child) == 'commonInfo'), None)
                        if common is None:
                            continue
                        number = next((child.text for child in common
                                       if name(child) == 'purchaseNumber' and child.text), None)
                        if number:
                            result['notices'] += 1
                            numbers.add(number.strip())
        except Exception as exc:
            result['error'] = type(exc).__name__
            break
    result['unique_numbers'] = len(numbers)
    return result


def size_probe():
    try:
        with urlopen(eis_docs.SOAP_URL + '?xsd=getDocsIP-ws-api.xsd', timeout=12) as response:
            schema = response.read(2_000_000).decode('utf-8', errors='replace')
        print(json.dumps({'stage': 'schema', 'available': True,
                          'bytes': len(schema),
                          'has_page_size': 'pageSize' in schema,
                          'has_region_request': 'getDocsByOrgRegionRequest' in schema}), flush=True)
    except Exception as exc:
        print(json.dumps({'stage': 'schema', 'available': False,
                          'error': type(exc).__name__}), flush=True)
    regions = (77, 50, 78, 6)
    results = []
    for region in regions:
        result = inspect_size(region)
        results.append(result)
        print(json.dumps({'stage': 'size', 'date': DAY.isoformat(), **result}, ensure_ascii=False), flush=True)
        if result.get('error') or result.get('errors'):
            break
    return results


def schema_probe():
    with urlopen(eis_docs.SOAP_URL + '?xsd=getDocsIP-ws-api.xsd', timeout=20) as response:
        schema = response.read(2_000_000).decode('utf-8', errors='replace')
    root = ET.fromstring(schema)
    terms = ('getDocsByOrgRegionRequest', 'orgRegion', 'documentType44', 'periodInfo', 'status')
    for term in terms:
        nodes = [node for node in root.iter()
                 if term.lower() in (node.attrib.get('name', '') + node.attrib.get('type', '')).lower()]
        print(json.dumps({'stage': 'schema_field', 'term': term,
                          'matches': [ET.tostring(node, encoding='unicode')[:6000] for node in nodes[:5]],
                          'count': len(nodes)}, ensure_ascii=False), flush=True)
    print(json.dumps({'stage': 'schema_size', 'bytes': len(schema)}), flush=True)


def nsi_probe():
    is_223 = os.environ.get('EIS_PROBE_MODE') == 'nsi_223'
    nsi_selector = ('<nsiCode223>nsiDocumentTypes223</nsiCode223>' if is_223
                    else '<nsiCode44>nsiDocumentTypes</nsiCode44>')
    body = f'''<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
        xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
      <soapenv:Header><individualPerson_token>{eis_docs.token()}</individualPerson_token></soapenv:Header>
      <soapenv:Body><ws:getNsiRequest>
        <index><id>{uuid.uuid4()}</id><createDateTime>{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')}</createDateTime><mode>PROD</mode></index>
        <selectionParams>{nsi_selector}<nsiKind>all</nsiKind></selectionParams>
      </ws:getNsiRequest></soapenv:Body>
    </soapenv:Envelope>'''.encode()
    with urlopen(Request(eis_docs.SOAP_URL, data=body,
                         headers={'Content-Type': 'text/xml; charset=utf-8'}),
                 timeout=eis_docs.REQUEST_TIMEOUT) as response:
        root = ET.fromstring(response.read())
    errors = [{name(child): eis_docs._redact((child.text or '')[:150]) for child in node}
              for node in root.iter() if name(node) == 'errorInfo']
    urls = [node.text.strip() for node in root.iter()
            if name(node) == 'archiveUrl' and node.text and node.text.strip()]
    report = {'stage': 'nsi', 'errors': errors, 'archives': len(urls), 'xml_roots': [],
              'notification_codes': [], 'catalog_counts': {}, 'public_priz_types': [],
              'public_ri223_types': []}
    codes = set()
    catalog_counts = Counter()
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme != 'https' or not (parts.hostname or '').endswith('.zakupki.gov.ru'):
            raise ValueError('untrusted archive host')
        with zipfile.ZipFile(io.BytesIO(eis_docs.download_archive(url))) as archive:
            for info in archive.infolist():
                if not info.filename.lower().endswith('.xml'):
                    continue
                xml = ET.fromstring(archive.read(info))
                report['xml_roots'].append(name(xml))
                for entry in xml.iter():
                    if name(entry) not in ('nsiDocumentTypes', 'item'):
                        continue
                    fields = {name(child): (child.text or '').strip() for child in entry}
                    subsystem = fields.get('subsystemType', fields.get('subsystem', ''))
                    public = fields.get('isDistributedPublicly', fields.get('distributedPublicly', ''))
                    actual = fields.get('isActual', fields.get('actual', ''))
                    catalog_counts[(subsystem, public, actual)] += 1
                    if (subsystem == 'PRIZ'
                            and public == 'true'
                            and actual == 'true'):
                        report['public_priz_types'].append({key: fields.get(key) for key in ('documentType', 'documentName')})
                    if subsystem == 'RI223' and public == 'true' and actual == 'true':
                        report['public_ri223_types'].append({key: fields.get(key) for key in ('documentType', 'documentName')})
                for node in xml.iter():
                    if node.text and 'notification' in node.text.lower() and len(node.text) < 100:
                        codes.add(node.text.strip())
    report['notification_codes'] = sorted(codes)
    report['catalog_counts'] = {'/'.join(key): count for key, count in sorted(catalog_counts.items())}
    if os.environ.get('EIS_PROBE_MODE') in ('nsi_details', 'nsi_223'):
        samples = []
        for url in urls:
            with zipfile.ZipFile(io.BytesIO(eis_docs.download_archive(url))) as archive:
                for info in archive.infolist():
                    if not info.filename.lower().endswith('.xml'):
                        continue
                    xml = ET.fromstring(archive.read(info))
                    samples.append({'root_children': [name(child) for child in xml][:15],
                                    'first_record': ET.tostring(xml[1] if is_223 else xml[0], encoding='unicode')[:3000]})
                    break
        report['samples'] = samples[:1]
    print(json.dumps(report, ensure_ascii=False), flush=True)


def rate_probe(stages):
    regions = (77, 50, 78, 6)
    counts = Counter()
    for interval, attempts in stages:
        started = time.monotonic()
        latencies = []
        for index in range(attempts):
            due = started + index * interval
            time.sleep(max(0, due-time.monotonic()))
            target = counts['attempts']
            day = DAY - dt.timedelta(days=target // len(regions))
            result = request_region(regions[target % len(regions)], day)
            result.pop('urls', None)
            latencies.append(result['seconds'])
            counts['attempts'] += 1
            counts['archives'] += result.get('archive_count', 0)
            if result.get('error') or result.get('errors'):
                print(json.dumps({'stage': 'rate_stopped', 'interval_seconds': interval,
                                  'attempts_total': counts['attempts'],
                                  'date': day.isoformat(), 'result': result},
                                 ensure_ascii=False), flush=True)
                return
        elapsed = time.monotonic()-started
        print(json.dumps({'stage': 'rate', 'interval_seconds': interval,
                          'attempts': attempts, 'elapsed_seconds': round(elapsed, 2),
                          'requests_per_minute': round(attempts*60/elapsed, 1),
                          'max_response_seconds': max(latencies),
                          'attempts_total': counts['attempts'],
                          'archives_total': counts['archives']}, ensure_ascii=False), flush=True)


def parallel_probe():
    regions = (77, 50, 78, 6)
    serial = 0
    for workers in (2, 4):
        started = time.monotonic()
        results = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = []
            for offset in range(20):
                index = serial + offset
                day = DAY - dt.timedelta(days=index // len(regions))
                futures.append(pool.submit(request_region, regions[index % len(regions)], day))
            for future in as_completed(futures):
                result = future.result()
                result.pop('urls', None)
                results.append(result)
                if result.get('error') or result.get('errors'):
                    for pending in futures:
                        pending.cancel()
                    break
        elapsed = time.monotonic()-started
        report = {'stage': 'parallel', 'workers': workers, 'completed': len(results),
                  'elapsed_seconds': round(elapsed, 2),
                  'requests_per_minute': round(len(results)*60/elapsed, 1),
                  'max_response_seconds': max((row['seconds'] for row in results), default=0),
                  'archives': sum(row.get('archive_count', 0) for row in results)}
        failures = [row for row in results if row.get('error') or row.get('errors')]
        if failures:
            report['failure'] = failures[0]
        print(json.dumps(report, ensure_ascii=False), flush=True)
        if failures:
            break
        serial += len(results)


if not eis_docs.token():
    raise RuntimeError('EIS token is not configured on TEST')
if connection.vendor != 'postgresql':
    raise RuntimeError('TEST probe requires PostgreSQL')
with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
    mode = os.environ.get('EIS_PROBE_MODE', 'size')
    if mode == 'config':
        settings = FilterSettings.objects.filter(pk=1).first()
        print(json.dumps({'stage': 'config',
                          'regions': (settings.regions or []) if settings else [],
                          'laws': (settings.laws or []) if settings else [],
                          'sources': (settings.sources or []) if settings else [],
                          'min_price': str(settings.min_price) if settings else None,
                          'window_days': settings.window_days if settings else None},
                         ensure_ascii=False), flush=True)
    elif mode == 'size':
        size_probe()
    elif mode == 'schema':
        schema_probe()
    elif mode in ('nsi', 'nsi_details', 'nsi_223'):
        nsi_probe()
    elif mode == 'rate':
        rate_probe(((1.0, 30), (0.5, 30), (0.25, 20)))
    elif mode == 'burst':
        rate_probe(((0.25, 20),))
    elif mode == 'parallel':
        parallel_probe()
    else:
        raise ValueError('invalid probe mode')
