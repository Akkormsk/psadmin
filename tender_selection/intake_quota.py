"""Shared per-provider request ledger, quota and point-request priority.

A receipt is committed before a network attempt, on its own PG connection.
Known rolling limits and provider retry-after windows are isolated by source.
"""
from contextlib import contextmanager
import datetime as dt
import time
from django.db import connections, DatabaseError

class SafeError(Exception):
    pass

QUOTA_BLOCK="quota_block"

def quota_wait(now,events,limits):
    due=now
    for seconds,limit in limits:
        window=[ts for ts in events if ts>now-dt.timedelta(seconds=seconds)]
        if len(window)>=limit:
            due=max(due,window[-limit]+dt.timedelta(seconds=seconds))
    return max(0.0,(due-now).total_seconds())

@contextmanager
def point_priority(timeout,source="eis"):
    db=connections["default"].copy(alias="intake_point_priority")
    try:
        db.ensure_connection();db.set_autocommit(True)
        with db.cursor() as cursor:
            if timeout is not None:
                cursor.execute("SELECT set_config('statement_timeout', %s, false)",[str(max(1,int(timeout*1000)))])
            cursor.execute("SELECT pg_advisory_lock_shared(hashtext(%s),0)",[f"psadmin-{source}-point-priority"])
        yield
    finally:
        db.close()

@contextmanager
def quota_cursor(*,primary=False,source="eis"):
    db=connections["default"].copy(alias="intake_quota")
    if db.vendor!="postgresql":
        raise SafeError("shared quota requires PostgreSQL")
    try:
        db.ensure_connection();db.set_autocommit(False)
        with db.cursor() as cursor:
            if primary:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s),0)",[f"psadmin-{source}-point-priority"])
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",[f"psadmin-{source}-quota"])
            yield cursor
        db.commit()
    except BaseException:
        db.rollback();raise
    finally:
        db.close()

def quota_state(cursor,adapter=None):
    if adapter is None:
        from .intake_registry import adapter_for
        adapter=adapter_for("eis")
    cursor.execute("SELECT clock_timestamp()")
    now=cursor.fetchone()[0]
    source=adapter.key
    seconds=max((s for s,_ in adapter.policy.limits),default=3600)
    cursor.execute("SELECT at FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind<>%s AND at>%s AND at<=%s ORDER BY at",
        [source,QUOTA_BLOCK,now-dt.timedelta(seconds=seconds),now])
    events=[row[0] for row in cursor.fetchall()]
    cursor.execute("SELECT max(at) FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind=%s AND at>%s",[source,QUOTA_BLOCK,now])
    blocked=cursor.fetchone()[0]
    delay=quota_wait(now,events,adapter.policy.limits)
    return now,max(delay,(blocked-now).total_seconds()) if blocked else delay

def reserve(adapter,kind,*,require_enabled=True,timeout=None):
    start=time.monotonic()
    if kind.startswith("secondary_") and timeout!=0:
        try:
            with point_priority(timeout,adapter.key):
                return _reserve(adapter,kind,require_enabled,timeout,start)
        except DatabaseError as exc:
            raise SafeError("priority quota reservation unavailable") from exc
    return _reserve(adapter,kind,require_enabled,timeout,start)

def _reserve(adapter,kind,require_enabled,timeout,start):
    from .intake_registry import selected
    import json
    while True:
        with quota_cursor(primary=kind.startswith("primary_"),source=adapter.key) as cursor:
            if require_enabled:
                cursor.execute("SELECT enabled,scope,controller FROM tender_selection_eisintakesettings WHERE id=1")
                row=cursor.fetchone()
                if not row or not row[0]:
                    raise SafeError("collection disabled")
                scope,controller=(json.loads(x) if isinstance(x,str) else x for x in row[1:])
                if not selected(scope,adapter.key) or not adapter.authorized(controller) or controller.get("source_faults",{}).get(adapter.key):
                    raise SafeError("collection disabled")
            now,delay=quota_state(cursor,adapter)
            if delay<=0:
                cursor.execute("INSERT INTO tender_selection_eisrequestreceipt (source,at,kind) VALUES (%s,%s,%s)",[adapter.key,now,kind])
                return
        if timeout is not None and time.monotonic()-start+delay>=timeout:
            raise SafeError("quota busy; request deferred")
        time.sleep(min(delay,adapter.policy.poll_interval))

def block(adapter,retry_after=None):
    with quota_cursor(source=adapter.key) as cursor:
        now,delay=quota_state(cursor,adapter)
        if retry_after and str(retry_after).isdigit():
            delay=max(delay,int(retry_after))
        elif delay<=0:
            # Known provider window, or the adapter's explicit retry policy.
            delay=max((s for s,_ in adapter.policy.limits),default=adapter.policy.poll_interval)
        cursor.execute("DELETE FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind=%s",[adapter.key,QUOTA_BLOCK])
        cursor.execute("INSERT INTO tender_selection_eisrequestreceipt (source,at,kind) VALUES (%s,%s,%s)",[adapter.key,now+dt.timedelta(seconds=delay),QUOTA_BLOCK])

def available(adapter,now):
    from .models import EisRequestReceipt
    rows=EisRequestReceipt.objects.filter(source=adapter.key)
    if rows.filter(kind=QUOTA_BLOCK,at__gt=now).exists():
        return False
    if not adapter.policy.limits:
        return True
    seconds=max(s for s,_ in adapter.policy.limits)
    events=list(rows.filter(at__gt=now-dt.timedelta(seconds=seconds),at__lte=now).exclude(kind=QUOTA_BLOCK).order_by("at").values_list("at",flat=True))
    return quota_wait(now,events,adapter.policy.limits)<=0
