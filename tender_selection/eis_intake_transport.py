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

# A separate short-lived PostgreSQL transaction commits a receipt BEFORE the
# actual HTTP attempt, even if the calling business transaction later rolls back.
# One advisory lock serializes quota accounting in all TEST processes.
QUOTA_BLOCK = "quota_block"
POINT_PRIORITY_LOCK = "psadmin-eis-point-priority"

@contextmanager
def point_priority(timeout):
    """A session lock signals a real waiting point request.
    It is released automatically when the caller disconnects.
    """
    db=connections["default"].copy(alias="eis_point_priority")
    try:
        db.ensure_connection()
        db.set_autocommit(True)
        with db.cursor() as cursor:
            if timeout is not None:
                cursor.execute("SELECT set_config('statement_timeout', %s, false)",[str(max(1,int(timeout*1000)))])
            cursor.execute("SELECT pg_advisory_lock_shared(hashtext(%s),0)",[POINT_PRIORITY_LOCK])
        yield
    finally:
        db.close()

@contextmanager
def quota_cursor(*, primary=False):
    db=connections["default"].copy(alias="eis_quota_direct")
    if db.vendor!="postgresql":
        raise SafeError("shared quota requires PostgreSQL")
    try:
        db.ensure_connection()
        db.set_autocommit(False)
        with db.cursor() as cursor:
            # Wait for point callers before taking the quota lock.
            if primary:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s),0)",[POINT_PRIORITY_LOCK])
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",["psadmin-eis-quota"])
            yield cursor
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()

def quota_state(cursor):
    cursor.execute("SELECT clock_timestamp()")
    now=cursor.fetchone()[0]
    cursor.execute("SELECT at FROM tender_selection_eisrequestreceipt WHERE kind<>%s AND at>%s AND at<=%s ORDER BY at",
                   [QUOTA_BLOCK,now-dt.timedelta(hours=1),now])
    events=[row[0] for row in cursor.fetchall()]
    cursor.execute("SELECT max(at) FROM tender_selection_eisrequestreceipt WHERE kind=%s AND at>%s",[QUOTA_BLOCK,now])
    blocked=cursor.fetchone()[0]
    delay=quota_wait(now,events)
    if blocked:
        delay=max(delay,(blocked-now).total_seconds())
    return now,delay

def acquire(kind, *, require_enabled=True, timeout=None):
    start=time.monotonic()
    if kind.startswith("secondary_") and timeout != 0:
        from django.db import DatabaseError
        try:
            with point_priority(timeout):
                return _acquire(kind,require_enabled,timeout,start)
        except DatabaseError as exc:
            raise SafeError("priority quota reservation unavailable") from exc
    return _acquire(kind,require_enabled,timeout,start)

def _acquire(kind,require_enabled,timeout,start):
    while True:
        with quota_cursor(primary=kind.startswith("primary_")) as cursor:
            if require_enabled:
                cursor.execute("SELECT enabled, COALESCE(scope->'sources', jsonb_build_array('eis')) ? 'eis' FROM tender_selection_eisintakesettings WHERE id=1")
                row=cursor.fetchone()
                if not row or not row[0] or not row[1]:
                    raise SafeError("collection disabled")
            now,delay=quota_state(cursor)
            if delay<=0:
                cursor.execute("INSERT INTO tender_selection_eisrequestreceipt (at,kind) VALUES (%s,%s)",[now,kind])
                return
        if timeout is not None and time.monotonic()-start+delay>=timeout:
            raise SafeError("quota busy; request deferred")
        # Recheck the gate between documented quota windows; never sleep on a
        # held lock or occupy a PostgreSQL connection while waiting.
        time.sleep(min(delay,POLL_INTERVAL))

def block_quota(retry_after=None):
    with quota_cursor() as cursor:
        now,delay=quota_state(cursor)
        if retry_after and str(retry_after).isdigit():
            delay=max(delay,int(retry_after))
        elif delay<=0:
            delay=3600
        cursor.execute("DELETE FROM tender_selection_eisrequestreceipt WHERE kind=%s",[QUOTA_BLOCK])
        cursor.execute("INSERT INTO tender_selection_eisrequestreceipt (at,kind) VALUES (%s,%s)",
                       [now+dt.timedelta(seconds=delay),QUOTA_BLOCK])

def secondary_open(request, *, timeout, kind):
    # Point requests have priority within the same rolling budget and wait
    # no longer than the caller's existing request timeout.
    parsed=urlsplit(request.full_url)
    if parsed.scheme!="https" or parsed.hostname!=HOST or parsed.username or parsed.password or parsed.port not in (None,443):
        raise SafeError("archive host not approved")
    started=time.monotonic()
    acquire(kind,require_enabled=False,timeout=timeout)
    remaining=timeout-(time.monotonic()-started)
    if remaining<=0:
        raise SafeError("quota busy; request deferred")
    try:
        return build_opener(NoRedirect()).open(request,timeout=remaining)
    except HTTPError as exc:
        if exc.code==429:
            block_quota(exc.headers.get("Retry-After"))
        raise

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
        if error in ("13","34"):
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
                if shutil.disk_usage(tempfile.gettempdir()).free<=len(chunk):
                    raise SafeError("insufficient temporary disk")
                output.write(chunk)
                size+=len(chunk)
        output.seek(0)
        return size
