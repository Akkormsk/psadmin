"""Read-only count of public competitive 44-FZ notices in EIS for seven rolling days.

Run inside TEST, where EIS_TOKEN is available. Every region/date/type cell is
requested once. A one-minute progress snapshot does not interrupt the scan.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import time
import uuid
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

from tender_selection import eis_docs
from tender_selection.regions import REGION_NAMES


DOCUMENT_TYPES = (
    "epNotificationEF2020", "epNotificationEOK2020",
    "epNotificationEZK2020", "epNotificationEZT2020",
)
PILOT_SECONDS = 60  # Owner-requested measurement, not a scan deadline.
WORKERS = 2  # Short TEST measurement: 174 successful requests/minute without ZIP reads.


def local_name(node):
    return node.tag.rsplit("}", 1)[-1]


def emit(**fields):
    print(json.dumps(fields, ensure_ascii=False, sort_keys=True), flush=True)


def request_archives(region, day, document_type):
    body = f'''<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
        xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
      <soapenv:Header><individualPerson_token>{eis_docs.token()}</individualPerson_token></soapenv:Header>
      <soapenv:Body><ws:getDocsByOrgRegionRequest>
        <index><id>{uuid.uuid4()}</id><createDateTime>{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')}</createDateTime><mode>PROD</mode></index>
        <selectionParams><orgRegion>{region:02d}</orgRegion><subsystemType>PRIZ</subsystemType>
          <documentType44>{document_type}</documentType44><periodInfo><exactDate>{day.isoformat()}</exactDate></periodInfo>
        </selectionParams>
      </ws:getDocsByOrgRegionRequest></soapenv:Body>
    </soapenv:Envelope>'''.encode()
    with urlopen(Request(eis_docs.SOAP_URL, data=body,
                         headers={"Content-Type": "text/xml; charset=utf-8"}),
                 timeout=eis_docs.REQUEST_TIMEOUT) as response:
        root = ET.fromstring(response.read())
    faults = [node for node in root.iter() if local_name(node) in ("Fault", "errorInfo")]
    if faults:
        codes = [child.text for node in faults for child in node
                 if local_name(child) == "code" and child.text]
        raise RuntimeError("EIS SOAP error " + ",".join(codes))
    if not any(local_name(node) == "getDocsByOrgRegionResponse" for node in root.iter()):
        raise RuntimeError("unexpected EIS response")
    return [node.text.strip() for node in root.iter()
            if local_name(node) == "archiveUrl" and node.text and node.text.strip()]


def publication_time(common):
    for key in ("publishDTInEIS", "publishDate"):
        value = next((node.text for node in common if local_name(node) == key and node.text), None)
        if value:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    return None


def scan_cell(region, day, document_type, start, end):
    archives = request_archives(region, day, document_type)
    counts = Counter()
    numbers = set()
    for url in archives:
        parts = urlsplit(url)
        if parts.scheme != "https" or not (parts.hostname or "").endswith(".zakupki.gov.ru"):
            raise RuntimeError("untrusted EIS archive host")
        data = eis_docs.download_archive(url)
        counts["archive_bytes"] += len(data)
        counts["archives"] += 1
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                if not info.filename.lower().endswith(".xml"):
                    continue
                counts["xml_files"] += 1
                root = ET.fromstring(archive.read(info))
                for notice in root.iter():
                    if local_name(notice) != document_type:
                        continue
                    counts["raw_notices"] += 1
                    common = next((node for node in notice if local_name(node) == "commonInfo"), None)
                    if common is None:
                        counts["missing_common_info"] += 1
                        continue
                    published = publication_time(common)
                    if published is None:
                        counts["missing_publication_time"] += 1
                        continue
                    if not start <= published < end:
                        counts["outside_window"] += 1
                        continue
                    number = next((node.text.strip() for node in common
                                   if local_name(node) == "purchaseNumber" and node.text), None)
                    if not number:
                        counts["missing_purchase_number"] += 1
                        continue
                    numbers.add(number)
                    counts["in_window_versions"] += 1
    return counts, numbers


def main():
    if not eis_docs.token():
        raise RuntimeError("EIS token absent")
    ended = dt.datetime.now(dt.timezone.utc)
    started_window = ended - dt.timedelta(days=7)
    days = [started_window.date() + dt.timedelta(days=index)
            for index in range((ended.date() - started_window.date()).days + 1)]
    regions = sorted(REGION_NAMES)
    cells = [(region, day, document_type) for day in days
             for document_type in DOCUMENT_TYPES for region in regions]
    began = time.monotonic()
    pilot_due = began + PILOT_SECONDS
    emit(phase="start", window_start=started_window.isoformat(), window_end=ended.isoformat(),
         law="44-FZ", subsystem="PRIZ", regions=regions, days=[str(day) for day in days],
         document_types=DOCUMENT_TYPES, total_cells=len(cells), workers=WORKERS,
         filters={"price": None, "status": None, "keywords": None, "okpd": None})
    totals = Counter()
    all_numbers = set()
    failed = []
    pilot_emitted = False
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        pending = {pool.submit(scan_cell, region, day, document_type, started_window, ended):
                   (region, day, document_type) for region, day, document_type in cells}
        first_pass_failures = []
        while pending:
            timeout = max(0, pilot_due - time.monotonic()) if not pilot_emitted else None
            done, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in done:
                region, day, document_type = pending.pop(future)
                try:
                    counts, numbers = future.result()
                    totals.update(counts)
                    all_numbers.update(numbers)
                    totals["completed_cells"] += 1
                    emit(phase="cell", region=region, day=str(day), document_type=document_type,
                         **counts)
                except Exception as exc:
                    first_pass_failures.append((region, day, document_type))
                    emit(phase="cell_retry_needed", region=region, day=str(day),
                         document_type=document_type, error=type(exc).__name__,
                         detail=eis_docs._redact(str(exc))[:200])
            if not pilot_emitted and time.monotonic() >= pilot_due:
                pilot_emitted = True
                emit(phase="pilot", elapsed_seconds=round(time.monotonic() - began, 2),
                     completed_cells=totals["completed_cells"], failed_cells=len(first_pass_failures),
                     unique_tenders=len(all_numbers), **{key: value for key, value in totals.items()
                                                         if key != "completed_cells"})
        # A second pass distinguishes a transient archive/network error from a
        # repeatable failure. A repeatable failure is reported as incomplete.
        for region, day, document_type in first_pass_failures:
            try:
                counts, numbers = scan_cell(region, day, document_type, started_window, ended)
                totals.update(counts)
                all_numbers.update(numbers)
                totals["completed_cells"] += 1
                emit(phase="cell_recovered", region=region, day=str(day),
                     document_type=document_type, **counts)
            except Exception as exc:
                failed.append({"region": region, "day": str(day),
                               "document_type": document_type, "error": type(exc).__name__,
                               "detail": eis_docs._redact(str(exc))[:200]})
                emit(phase="cell_error", **failed[-1])
    if not pilot_emitted:
        emit(phase="pilot", elapsed_seconds=round(time.monotonic() - began, 2),
             completed_cells=totals["completed_cells"], failed_cells=len(failed),
             unique_tenders=len(all_numbers))
    complete = not failed and not totals["missing_common_info"] and not totals["missing_publication_time"] and not totals["missing_purchase_number"]
    emit(phase="complete" if complete else "incomplete",
         elapsed_seconds=round(time.monotonic() - began, 2), total_cells=len(cells),
         completed_cells=totals["completed_cells"], failed_cells=failed,
         unique_tenders=len(all_numbers), **{key: value for key, value in totals.items()
                                         if key != "completed_cells"})
    if not complete:
        raise RuntimeError("EIS scan incomplete; see cell_error and counters")


if __name__ == "__main__":
    main()
