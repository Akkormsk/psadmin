"""Bounded read-only TEST probe of EIS regional archive sizes and request cadence."""
import datetime as dt
import io
import json
import os
import time
import uuid
import zipfile
from collections import Counter
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')
django.setup()

from django.db import connection, transaction
from tender_selection import eis_docs
from tender_selection.models import FilterSettings
from tender_selection.regions import REGION_NAMES

DOCUMENT_TYPE = 'epNotificationEF2020'
DAY = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)


def name(node):
    return node.tag.rsplit('}', 1)[-1]


def request_region(region):
    body = f'''<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
        xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
      <soapenv:Header><individualPerson_token>{eis_docs.token()}</individualPerson_token></soapenv:Header>
      <soapenv:Body><ws:getDocsByOrgRegionRequest>
        <index><id>{uuid.uuid4()}</id><createDateTime>{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')}</createDateTime><mode>PROD</mode></index>
        <selectionParams><orgRegion>{region:02d}</orgRegion><subsystemType>PRIZ</subsystemType>
          <documentType44>{DOCUMENT_TYPE}</documentType44><periodInfo><exactDate>{DAY.isoformat()}</exactDate></periodInfo>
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
                'error': type(exc).__name__}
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


def rate_probe():
    settings = FilterSettings.objects.filter(pk=1).first()
    selected = sorted({int(value) for value in (settings.regions or [])
                       if str(value).isdigit() and int(value) in REGION_NAMES}) if settings else []
    regions = selected or sorted(REGION_NAMES)
    counts = Counter()
    for interval, attempts in ((1.0, 30), (0.5, 30), (0.25, 20)):
        started = time.monotonic()
        latencies = []
        for index in range(attempts):
            due = started + index * interval
            time.sleep(max(0, due-time.monotonic()))
            result = request_region(regions[counts['attempts'] % len(regions)])
            result.pop('urls', None)
            latencies.append(result['seconds'])
            counts['attempts'] += 1
            counts['archives'] += result['archive_count']
            if result.get('error') or result.get('errors'):
                print(json.dumps({'stage': 'rate_stopped', 'interval_seconds': interval,
                                  'attempts_total': counts['attempts'], 'result': result},
                                 ensure_ascii=False), flush=True)
                return
        elapsed = time.monotonic()-started
        print(json.dumps({'stage': 'rate', 'interval_seconds': interval,
                          'attempts': attempts, 'elapsed_seconds': round(elapsed, 2),
                          'requests_per_minute': round(attempts*60/elapsed, 1),
                          'max_response_seconds': max(latencies),
                          'attempts_total': counts['attempts'],
                          'archives_total': counts['archives']}, ensure_ascii=False), flush=True)


if not eis_docs.token():
    raise RuntimeError('EIS token is not configured on TEST')
if connection.vendor != 'postgresql':
    raise RuntimeError('TEST probe requires PostgreSQL')
with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
    mode = os.environ.get('EIS_PROBE_MODE', 'size')
    if mode == 'size':
        size_probe()
    elif mode == 'rate':
        rate_probe()
    else:
        raise ValueError('invalid probe mode')
