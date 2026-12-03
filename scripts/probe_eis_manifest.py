"""Read-only EIS manifest pilot. No Django setup, database, AI or Gosplan."""
import collections
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
import zipfile
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from xml.sax.saxutils import escape

SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
WS = "http://zakupki.gov.ru/fz44/get-docs-ip/ws"
HOST = "int.zakupki.gov.ru"
ENDPOINT = "https://" + HOST + "/eis-integration/services/getDocsIP"
TOKEN = os.environ.get("EIS_TOKEN", "").strip()
CALLS = collections.Counter()
LAST = 0.0

class SafeError(Exception):
    pass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise SafeError("redirect rejected; inspect trusted host separately")

OPENER = build_opener(NoRedirect())

def emit(**fields):
    print(json.dumps(fields, ensure_ascii=False, sort_keys=True), flush=True)

def name(e):
    return e.tag.rsplit("}", 1)[-1]

def children(e, tag):
    return [x for x in e if name(x) == tag]

def one(e, tag):
    xs = children(e, tag)
    if len(xs) != 1:
        raise SafeError("expected exactly one " + tag)
    return xs[0]

def val(e, tag):
    return (one(e, tag).text or "").strip()

def uid(value):
    try:
        return uuid.UUID(value).hex
    except ValueError:
        raise SafeError("invalid UUID") from None

def paced_open(req, kind):
    global LAST
    # Deliberately serial pilot; conservative pacing, not a throughput benchmark.
    time.sleep(max(0, LAST + 1.1 - time.monotonic()))
    LAST = time.monotonic()
    CALLS[kind] += 1
    try:
        return OPENER.open(req, timeout=120)
    except HTTPError as e:
        raise SafeError("HTTP " + str(e.code)) from None

def parse(data):
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise SafeError("unsafe XML declaration")
    return ET.fromstring(data)

def call(method, payload, original_uid=None):
    request_id = str(uuid.uuid4())
    created = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:w="{WS}">'
            f'<s:Header><individualPerson_token>{escape(TOKEN)}</individualPerson_token></s:Header>'
            f'<s:Body><w:{method}Request><index><id>{request_id}</id>'
            f'<createDateTime>{created}</createDateTime><mode>PROD</mode></index>'
            f'{payload}</w:{method}Request></s:Body></s:Envelope>').encode()
    start = time.monotonic()
    with paced_open(Request(ENDPOINT, data=body, headers={"Content-Type":"text/xml; charset=utf-8"}), "soap") as response:
        raw = response.read()
        status = response.status
        content_type = response.headers.get_content_type()
    emit(phase="transport", method=method, request_id=request_id,
         http_status=status, content_type=content_type, response_bytes=len(raw),
         elapsed=round(time.monotonic()-start,3))
    info, error = decode_response(raw, method, request_id, original_uid)
    emit(phase="soap", method=method, request_id=request_id,
         elapsed=round(time.monotonic()-start, 3), error_code=error)
    return request_id, info, error

def decode_response(raw, method, request_id, original_uid=None):
    root = parse(raw)
    bodies = children(root,"Body")
    body_nodes = list(bodies[0]) if len(bodies)==1 else []
    expected = [n for n in body_nodes if name(n)==method+"Response"]
    if root.tag != "{"+SOAP+"}Envelope" or len(bodies)!=1 or len(body_nodes)!=1 or len(expected)!=1 or expected[0].tag != "{"+WS+"}"+method+"Response":
        # Log only XML element names and enumerated fault categories, never raw
        # response text, URLs, arbitrary headers or token-bearing error details.
        faults = [n for n in body_nodes if name(n)=="Fault"]
        fault_text = " ".join((n.text or "") for f in faults for n in f.iter()).lower()
        categories = {
            "access": ("access denied","forbidden","unauthorized","доступ","авторизац"),
            "token": ("token","токен"),
            "quota": ("quota","limit","лимит","квот"),
            "blocked": ("blocked","блокир"),
            "validation": ("schema","validation","валидац"),
            "internal": ("internal","внутренн","непредвиденн"),
        }
        matches = [k for k,words in categories.items() if any(w in fault_text for w in words)]
        error_codes = [(n.text or "").strip() for n in root.iter() if name(n)=="code" and re.fullmatch(r"[0-9]{1,3}",(n.text or "").strip())]
        def safe_name(n):
            tag = name(n)
            return tag if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,79}", tag) and (not TOKEN or TOKEN not in tag) else "[redacted]"
        emit(phase="unexpected_response", method=method, request_id=request_id,
             root=safe_name(root), root_children=[safe_name(n) for n in root][:20],
             body_children=[safe_name(n) for n in body_nodes][:20],
             fault_children=[safe_name(n) for f in faults for n in f][:20],
             fault_categories=matches, error_codes=error_codes[:20])
        raise SafeError("SOAP Fault" if faults else "unexpected response structure")
    node = expected[0]
    if uid(val(one(node, "index"), "refId")) != uid(request_id):
        raise SafeError("response refId mismatch")
    if method == "getPreparedPart":
        if not original_uid or uid(val(node,"docRequestUid")) != uid(original_uid):
            raise SafeError("response docRequestUid mismatch")
        choices = [n for n in node if name(n) in ("dataInfo","errorInfo")]
        if len(choices)!=1:
            raise SafeError("invalid prepared response choice")
        if name(choices[0])=="errorInfo":
            return None, error_code(choices[0])
        info = choices[0]
        ready = val(info,"isPreparationCompleted")
        if ready not in ("true","false","1","0"):
            raise SafeError("invalid preparation flag")
        if any(name(n) not in ("isPreparationCompleted","preparedPartInfo","preparedNotDownloadPartInfo") for n in info):
            raise SafeError("unexpected prepared data element")
        return info,None
    info = one(node,"dataInfo")
    tags = {name(n) for n in info}
    if tags == {"errorInfo"}:
        return None,error_code(one(info,"errorInfo"))
    if tags == {"noData"}:
        if val(info,"noData") not in ("true","1"):
            raise SafeError("invalid noData")
        return info,None
    if tags == {"archiveUrl"} and all((n.text or "").strip() for n in info):
        return info,None
    raise SafeError("invalid regional response choice")

def error_code(node):
    code = val(node,"code")
    if not re.fullmatch(r"[+-]?[0-9]{1,10}",code):
        raise SafeError("invalid EIS error code")
    val(node,"message")  # required by XSD; never print potentially sensitive message
    return str(int(code))


def archive_url(url, request_id):
    p = urlsplit(url)
    if p.scheme != "https" or p.hostname != HOST or p.username or p.password or p.port not in (None,443):
        raise SafeError("archive host not approved")
    q = parse_qs(p.query)
    if len(q.get("docRequestUid",[]))!=1 or len(q.get("compoundUid",[]))!=1:
        raise SafeError("missing or ambiguous archive URL identifiers")
    if request_id and uid(q.get("docRequestUid", [""])[0]) != uid(request_id):
        raise SafeError("archive request id mismatch")
    return uid(q.get("compoundUid", [""])[0])

def manifest_entries(info, tag, request_id):
    result = {}
    for item in children(info, tag):
        ident = uid(val(item, "dsUid"))
        url = val(item, "url")
        if archive_url(url, request_id) != ident or ident in result:
            raise SafeError("manifest identity mismatch or duplicate within " + tag)
        result[ident] = url
    return result

def scan_zip(f, target, stats, records):
    with zipfile.ZipFile(f) as z:
        for item in z.infolist():
            if item.is_dir():
                continue
            with z.open(item) as source:
                if item.filename.lower().endswith(".zip"):
                    with tempfile.TemporaryFile() as nested:
                        while chunk := source.read(1024*1024):
                            nested.write(chunk)
                        nested.seek(0)
                        scan_zip(nested, target, stats, records)
                elif item.filename.lower().endswith(".xml"):
                    raw = source.read()  # One XML only; ZIP itself is streamed to disk.
                    root = parse(raw)
                    stats["xml"] += 1
                    found = 0
                    for node in root.iter():
                        if name(node) != target:
                            continue
                        found += 1
                        fields = collections.defaultdict(list)
                        for x in node.iter():
                            if name(x) in ("purchaseNumber","registrationNumber","regNumber","versionNumber","version","publishDTInEIS","publishDate","id") and x.text:
                                fields[name(x)].append(x.text.strip())
                        number = next(iter(fields["purchaseNumber"] or fields["registrationNumber"] or fields["regNumber"]), "")
                        if not number:
                            raise SafeError("notice without purchase number")
                        canonical = ET.canonicalize(ET.tostring(node, encoding="unicode"), rewrite_prefixes=True)
                        digest = hashlib.sha256(canonical.encode()).hexdigest()
                        records.add((number,digest))
                        stats["notices"] += 1
                    if not found:
                        raise SafeError("XML without requested notice type")
                else:
                    while source.read(1024*1024):
                        pass
                    stats["other_files"] += 1

def fetch(url, request_id, target, records):
    ident = archive_url(url, request_id)
    stats = collections.Counter()
    h = hashlib.sha256()
    start = time.monotonic()
    with tempfile.TemporaryFile() as f:
        with paced_open(Request(url,headers={"individualPerson_token":TOKEN}),"download") as response:
            while chunk := response.read(1024*1024):
                f.write(chunk)
                h.update(chunk)
                stats["bytes"] += len(chunk)
        f.seek(0)
        scan_zip(f,target,stats,records)
    emit(phase="archive", ds_uid=ident, sha256=h.hexdigest(),
         elapsed=round(time.monotonic()-start,3), **stats)
    return stats

def cell(region, day, hour, law, subsystem, target):
    begin = time.monotonic()
    # UTC is deliberate: avoids ambiguity in offsetTimeZone units for pilot.
    if hour == "day":
        period = f"<exactDate>{day}+00:00</exactDate>"
    else:
        period = f"<oneHourInfo><date>{day}</date><fromHour>{int(hour)}</fromHour><offsetTimeZone>0</offsetTimeZone></oneHourInfo>"
    params = (f"<selectionParams><orgRegion>{region}</orgRegion><subsystemType>{subsystem}</subsystemType>"
              f"<documentType{law}>{target}</documentType{law}><periodInfo>{period}</periodInfo></selectionParams>")
    request_id, info, error = call("getDocsByOrgRegion", params)
    if error is not None:
        raise SafeError("EIS code " + error)
    nodata = children(info,"noData")
    initial = children(info,"archiveUrl")
    records = set()
    stats = collections.Counter()
    if nodata:
        if len(nodata)!=1 or (nodata[0].text or "").strip() not in ("true","1") or initial:
            raise SafeError("inconsistent noData")
        emit(phase="cell", hour=hour, status="noData", unique_notices=0, unique_tenders=0)
        return records
    if not initial:
        raise SafeError("no initial archive URLs and no explicit noData")
    initial_ids = {archive_url((x.text or "").strip(),request_id) for x in initial}
    known_ids = set(initial_ids)
    while True:
        time.sleep(10)
        _, info, error = call("getPreparedPart",f"<docRequestUid>{request_id}</docRequestUid>",original_uid=request_id)
        if error == "39":
            continue
        if error is not None:
            raise SafeError("EIS code " + error)
        ready = val(info,"isPreparationCompleted")
        if ready not in ("true","false","1","0"):
            raise SafeError("invalid preparation flag")
        prepared = manifest_entries(info, "preparedPartInfo", request_id)
        pending = manifest_entries(info, "preparedNotDownloadPartInfo", request_id)
        # Live run 47182048212: ready=true, prepared empty, pending nonempty.
        # Both lists are allowed to be absent by XSD; consume their union.
        # This differs from the documented all-prepared-list recipe.
        manifest = {**prepared, **pending}
        known_ids.update(manifest)
        emit(phase="manifest", hour=hour, complete=ready in ("true","1"),
             initial_count=len(initial_ids), prepared_count=len(prepared),
             not_downloaded=len(pending), union_count=len(manifest),
             previously_seen_count=len(known_ids),
             pending_missing_from_prepared=len(pending.keys()-prepared.keys()))
        if ready in ("true","1"):
            break
    if not known_ids.issubset(manifest) or not manifest:
        raise SafeError("final manifest missing initial archive identifiers")
    for url in manifest.values():
        stats.update(fetch(url,request_id,target,records))
    if not records:
        raise SafeError("nonempty manifest produced no requested notices")
    emit(phase="cell", hour=hour, status="complete", archives=len(manifest),
         unique_notices=len(records), unique_tenders=len({n for n,_ in records}),
         elapsed=round(time.monotonic()-begin,3), **stats)
    return records

def main():
    if not TOKEN:
        raise SafeError("EIS_TOKEN missing in TEST environment")
    mode, region, day, period, law, subsystem, target = sys.argv[1].split(":")
    if mode != "manifest" or not re.fullmatch(r"\d{2}",region) or law not in ("44","223") or not re.fullmatch(r"[A-Za-z0-9]+",subsystem) or not re.fullmatch(r"[A-Za-z0-9_]+",target):
        raise SafeError("invalid pilot parameters")
    date = dt.date.fromisoformat(day)
    if date >= dt.datetime.now(dt.timezone.utc).date()-dt.timedelta(days=1):
        raise SafeError("choose a fully settled UTC day (at least two calendar days earlier)")
    if period not in ("day","compare") and not re.fullmatch(r"(?:[0-9]|1[0-9]|2[0-3])",period):
        raise SafeError("invalid period")
    emit(phase="start", region=region, date=day, period=period, law=law,
         subsystem=subsystem, document_type=target, timezone="UTC")
    daily = cell(region,day,"day" if period=="compare" else period,law,subsystem,target)
    if period == "compare":
        hourly = set()
        for hour in range(24):
            hourly.update(cell(region,day,str(hour),law,subsystem,target))
        only_day = daily-hourly
        only_hour = hourly-daily
        emit(phase="comparison", daily=len(daily), hourly=len(hourly),
             day_only=len(only_day), hour_only=len(only_hour),
             day_only_numbers=sorted({n for n,_ in only_day}),
             hour_only_numbers=sorted({n for n,_ in only_hour}),
             equal=daily==hourly)
    emit(phase="complete", calls=dict(CALLS))

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Do not dump remote XML, URLs, exception traceback or auth header.
        emit(phase="incomplete", error_type=type(e).__name__,
             reason=str(e) if isinstance(e,SafeError) else "see error type; sensitive details suppressed",
             calls=dict(CALLS))
        sys.exit(1)
