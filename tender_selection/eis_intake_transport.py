"""Validated getDocsIP protocol and shared TEST quota receipts.
No business filtering, storage of response bodies, or arbitrary pacing.
"""
import datetime as dt
import os
import re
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

class SafeError(Exception):
    pass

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



def quota_wait(now, events):
    due = now
    for seconds, limit in ((60, MINUTE_LIMIT), (3600, HOUR_LIMIT)):
        window = [ts for ts in events if ts > now-dt.timedelta(seconds=seconds)]
        if len(window) >= limit:
            due = max(due, window[-limit] + dt.timedelta(seconds=seconds))
    return max(0.0, (due-now).total_seconds())

def acquire(kind, *, require_enabled=True, timeout=None):
    """Serialize actual attempts, including retries, across TEST web/worker.
    PostgreSQL row lock provides process-wide accounting. PROD is not modified:
    activation requires verifying that its token is not an unaccounted consumer.
    """
    from .models import EisIntakeSettings, EisRequestReceipt
    start = time.monotonic()
    while True:
        try:
            with transaction.atomic():
                EisIntakeSettings.load()
                config = EisIntakeSettings.objects.select_for_update().get(pk=1)
                if require_enabled and not config.enabled:
                    raise SafeError("collection disabled")
                now = timezone.now()
                events = list(EisRequestReceipt.objects.filter(at__gt=now-dt.timedelta(hours=1)).order_by("at").values_list("at",flat=True))
                delay = quota_wait(now, events)
                block = config.controller.get("quota_block_until")
                if block:
                    end = dt.datetime.fromisoformat(block)
                    delay = max(delay, (end-now).total_seconds())
                if delay <= 0:
                    EisRequestReceipt.objects.create(at=now,kind=kind)
                    return
        finally:
            # The discovery worker owns this thread and may close its DB connection.
            # Never close a caller's enclosing transaction.
            if not connections["default"].in_atomic_block:
                connections.close_all()
        if timeout is not None and time.monotonic()-start+delay >= timeout:
            raise SafeError("quota busy; request deferred")
        time.sleep(delay)

def block_quota(retry_after=None):
    from .models import EisIntakeSettings, EisRequestReceipt
    with transaction.atomic():
        config=EisIntakeSettings.objects.select_for_update().get(pk=1)
        now=timezone.now()
        recent=list(EisRequestReceipt.objects.filter(at__gt=now-dt.timedelta(hours=1)).order_by("at").values_list("at",flat=True))
        wait=quota_wait(now,recent)
        if retry_after and str(retry_after).isdigit():
            wait=max(wait,int(retry_after))
        elif wait <= 0:
            # Provider rejected despite local receipt budget: unknown external
            # use or provider window. Wait until the documented hour resets.
            wait=3600
        config.controller={**config.controller,"quota_block_until":(now+dt.timedelta(seconds=wait)).isoformat()}
        config.save(update_fields=["controller"])

class Client:
    def __init__(self, token=None, reserve=acquire):
        self.token=(token if token is not None else os.getenv("EIS_TOKEN","")).strip()
        if not self.token:
            raise SafeError("EIS_TOKEN missing")
        self.reserve=reserve

    def open(self, req, kind):
        self.reserve(kind)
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
        info,error=decode_response(raw,method,request_id,original_uid)
        if error == "13":
            block_quota()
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
                output.write(chunk)
                size+=len(chunk)
        output.seek(0)
        return size
