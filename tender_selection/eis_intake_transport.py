"""Validated getDocsIP protocol and shared TEST quota receipts.
No business filtering, storage of response bodies, or arbitrary pacing.
"""
from contextlib import contextmanager
import datetime as dt
import os
import re
import shutil
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from xml.sax.saxutils import escape
from django.db import transaction, connections
from django.utils import timezone

SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
WS = "http://zakupki.gov.ru/fz44/get-docs-ip/ws"
HOST = "int.zakupki.gov.ru"
ENDPOINT = "https://" + HOST + "/eis-integration/services/getDocsIP"
# Source: EIS TFF 16.3.3 / 17.0, IP/individualPerson token.
MINUTE_LIMIT = 90
HOUR_LIMIT = 4000
POLL_INTERVAL = 10
HOUR_LAG = dt.timedelta(hours=2)
# Existing verified transport safety timeout, not a throughput restriction.
TRANSPORT_TIMEOUT = 120

from .intake_quota import SafeError

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise SafeError("redirect rejected")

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


def parse(data):
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise SafeError("unsafe XML declaration")
    return ET.fromstring(data)


def decode_response(raw, method, request_id, original_uid=None):
    root = parse(raw)
    bodies = children(root,"Body")
    body_nodes = list(bodies[0]) if len(bodies)==1 else []
    expected = [n for n in body_nodes if name(n)==method+"Response"]
    if root.tag != "{"+SOAP+"}Envelope" or len(bodies)!=1 or len(body_nodes)!=1 or len(expected)!=1 or expected[0].tag != "{"+WS+"}"+method+"Response":
        faults = [n for n in body_nodes if name(n) == "Fault"]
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


def quota_diagnostic(raw,code,*,method="",request_id=""):
    """Extract only approved fields from a quota error. Never retain raw XML/message."""
    root=parse(raw)
    message=next((val(n,"message") for n in root.iter() if name(n)=="errorInfo" and error_code(n)==str(code)),"")
    normalized=" ".join(message.casefold().split())
    if re.search(r"от всех пользовател|всеми пользовател|all users",normalized):
        scope="service"
    elif re.search(r"одним пользовател|данного пользовател|для пользовател|от пользователя|персональн|индивидуальн|токен",normalized):
        scope="user"
    else:
        scope="unknown"
    window=3600 if re.search(r"в час|в течение часа|за час|часов|per hour",normalized) else 60 if re.search(r"в минуту|за минуту|per minute",normalized) else None
    # Extract the number only when attached to an explicit quota phrase.
    match=re.search(r"(?:ограничено значением|лимит(?: составляет| равен)?|limit(?: is)?)[\s:]+([0-9][0-9 ,\.\u00a0\u202f]*[0-9]|[0-9])",normalized)
    digits=re.sub(r"[^0-9]","",match.group(1)) if match else ""
    limit=int(digits) if digits and len(digits)<=10 else None
    try: safe_id=str(uuid.UUID(request_id)) if request_id else ""
    except (ValueError,AttributeError): safe_id=""
    return {"code":str(code),"scope":scope,"reported_limit":limit,"window_seconds":window,
            "method":method if method in ("getDocsByOrgRegion","getPreparedPart","getDocsByReestrNumber","getNsi") else "other",
            "request_id":safe_id}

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



# Compatibility exports for existing callers and protocol tests.
from .intake_quota import QUOTA_BLOCK, quota_wait as _quota_wait, reserve, block, success, point_priority, quota_cursor, quota_state

def quota_wait(now,events):
    return _quota_wait(now,events,((60,MINUTE_LIMIT),(3600,HOUR_LIMIT)))

def acquire(kind,*,require_enabled=True,timeout=None):
    from .intake_registry import adapter_for
    return reserve(adapter_for("eis"),kind,require_enabled=require_enabled,timeout=timeout)

def block_quota(retry_after=None,*,diagnostic=None,attempt_at=None):
    from .intake_registry import adapter_for
    return block(adapter_for("eis"),retry_after,diagnostic=diagnostic,attempt_at=attempt_at)

def quota_success(attempt_at):
    from .intake_registry import adapter_for
    return success(adapter_for("eis"),attempt_at)

def secondary_open(request, *, timeout, kind):
    from .eis_intake_rules import source_network_enabled
    if not source_network_enabled():
        raise SafeError("EIS network is disabled in this environment")
    # Point requests have priority within the same rolling budget and wait
    # no longer than the caller's existing request timeout.
    parsed=urlsplit(request.full_url)
    if parsed.scheme!="https" or parsed.hostname!=HOST or parsed.username or parsed.password or parsed.port not in (None,443):
        raise SafeError("archive host not approved")
    started=time.monotonic()
    attempt_at=acquire(kind,require_enabled=False,timeout=timeout)
    remaining=timeout-(time.monotonic()-started)
    if remaining<=0:
        raise SafeError("quota busy; request deferred")
    try:
        response=build_opener(NoRedirect()).open(request,timeout=remaining)
        response._intake_attempt_at=attempt_at
        return response
    except HTTPError as exc:
        if exc.code==429:
            block_quota(exc.headers.get("Retry-After"))
        raise

class Client:
    def __init__(self, token=None, reserve=acquire):
        from .eis_intake_rules import source_network_enabled
        if not source_network_enabled():
            raise SafeError("EIS network is disabled in this environment")
        self.token=(token if token is not None else os.getenv("EIS_TOKEN","")).strip()
        if not self.token:
            raise SafeError("EIS_TOKEN missing")
        self.reserve=reserve

    def open(self, req, kind):
        self.attempt_at=self.reserve(kind)
        try:
            return build_opener(NoRedirect()).open(req,timeout=TRANSPORT_TIMEOUT)
        except HTTPError as exc:
            if exc.code == 429:
                block_quota(exc.headers.get("Retry-After"))
            raise SafeError("HTTP "+str(exc.code)) from None

    def call(self, method, payload, original_uid=None):
        request_id=str(uuid.uuid4())
        created=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        body=(f'<s:Envelope xmlns:s="{SOAP}" xmlns:w="{WS}"><s:Header><individualPerson_token>{escape(self.token)}</individualPerson_token></s:Header>'
              f'<s:Body><w:{method}Request><index><id>{request_id}</id><createDateTime>{created}</createDateTime><mode>PROD</mode></index>'
              f'{payload}</w:{method}Request></s:Body></s:Envelope>').encode()
        with self.open(Request(ENDPOINT,data=body,headers={"Content-Type":"text/xml; charset=utf-8"}),"primary_soap") as response:
            raw=response.read()
            retry_after=getattr(response,"headers",{}).get("Retry-After")
        info,error=decode_response(raw,method,request_id,original_uid)
        if error in ("13","34"):
            block_quota(retry_after,diagnostic=quota_diagnostic(raw,error,method=method,request_id=request_id),attempt_at=getattr(self,"attempt_at",None))
        elif error is None or error=="39":
            quota_success(getattr(self,"attempt_at",None))
        return request_id,info,error

    def manifest(self, region, start, period, target):
        day=start.date().isoformat()
        if period == "day":
            selection=f"<exactDate>{day}+00:00</exactDate>"
        else:
            selection=f"<oneHourInfo><date>{day}</date><fromHour>{start.hour}</fromHour><offsetTimeZone>0</offsetTimeZone></oneHourInfo>"
        params=(f"<selectionParams><orgRegion>{escape(region)}</orgRegion><subsystemType>PRIZ</subsystemType>"
                f"<documentType44>{escape(target)}</documentType44><periodInfo>{selection}</periodInfo></selectionParams>")
        request_id,info,error=self.call("getDocsByOrgRegion",params)
        if error is not None:
            raise SafeError("EIS code "+error)
        if children(info,"noData"):
            return request_id,{}
        known={}
        for n in children(info,"archiveUrl"):
            url=(n.text or "").strip()
            known[archive_url(url,request_id)]=url
        if not known:
            raise SafeError("empty initial manifest")
        # Wait only the documented minimum between polls. Union all identifiers
        # from initial and subsequent responses; later lists can omit a known ID.
        while True:
            time.sleep(POLL_INTERVAL)
            _,info,error=self.call("getPreparedPart",f"<docRequestUid>{request_id}</docRequestUid>",request_id)
            if error=="39":
                continue
            if error is not None:
                raise SafeError("EIS code "+error)
            for tag in ("preparedPartInfo","preparedNotDownloadPartInfo"):
                known.update(manifest_entries(info,tag,request_id))
            if val(info,"isPreparationCompleted") in ("true","1"):
                return request_id,known

    def download(self, url, request_id, output):
        archive_url(url,request_id)
        size=0
        with self.open(Request(url,headers={"individualPerson_token":self.token}),"primary_get") as response:
            while chunk:=response.read(1024*1024):
                if shutil.disk_usage(tempfile.gettempdir()).free<=len(chunk):
                    raise SafeError("insufficient temporary disk")
                output.write(chunk)
                size+=len(chunk)
        output.seek(0)
        return size
