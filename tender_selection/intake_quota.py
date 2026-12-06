"""Shared per-provider request ledger, quota and point-request priority.

A receipt is committed before a network attempt, on its own PG connection.
Known rolling limits and provider retry-after windows are isolated by source.
"""
from contextlib import contextmanager
import datetime as dt
import json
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

def _controller(cursor):
    cursor.execute("SELECT controller FROM tender_selection_eisintakesettings WHERE id=1")
    row=cursor.fetchone()
    return (json.loads(row[0]) if isinstance(row[0],str) else row[0]) if row else {}

def _save_source(cursor,key,source,value):
    # Source-local atomic updates; preserve settings, telemetry and other providers.
    cursor.execute("UPDATE tender_selection_eisintakesettings SET controller=jsonb_set(controller,ARRAY[%s],COALESCE(controller->%s,'{}'::jsonb)||jsonb_build_object(%s,%s::jsonb),true) WHERE id=1",
                   [key,key,source,json.dumps(value,ensure_ascii=False)])

def _timestamp(value):
    return dt.datetime.fromisoformat(value) if value else None

def recovery_wait(now,recovery):
    due=_timestamp(recovery.get("next_at"))
    return max(0.0,(due-now).total_seconds()) if due else 0.0

def recovery_baseline(adapter,now,attempt_at=None):
    # A verified sustainable request spacing, or the provider's own polling
    # cadence when a throughput quota is not known. Include measured latency.
    spacing=1/adapter.policy.rate if adapter.policy.rate else adapter.policy.poll_interval
    latency=max(0.0,(now-attempt_at).total_seconds()) if isinstance(attempt_at,dt.datetime) else 0.0
    return max(spacing,latency)

def rejected_recovery(adapter,now,previous,attempt_at=None):
    baseline=recovery_baseline(adapter,now,attempt_at)
    old=float(previous.get("interval",0))
    last=_timestamp(previous.get("rejected_at"))
    # Concurrent requests already issued before the previous rejection are
    # not independent recovery attempts. Do not multiply their feedback.
    fresh=not last or not isinstance(attempt_at,dt.datetime) or attempt_at>=last
    interval=max(baseline,old)+(baseline if fresh else 0)
    return {"interval":interval,"baseline":baseline,
            "rejected_at":now.isoformat(),"next_at":(now+dt.timedelta(seconds=interval)).isoformat()}

def accepted_recovery(now,previous,attempt_at):
    if not previous or not isinstance(attempt_at,dt.datetime):
        return previous
    rejected=_timestamp(previous.get("rejected_at"))
    accepted=_timestamp(previous.get("accepted_at"))
    if (rejected and attempt_at<rejected) or (accepted and attempt_at<=accepted):
        return previous
    interval=previous["interval"]/2
    if interval<=previous["baseline"]:
        return {}
    return {**previous,"interval":interval,"accepted_at":attempt_at.isoformat(),
            "next_at":(attempt_at+dt.timedelta(seconds=interval)).isoformat()}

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
    recovery=_controller(cursor).get("quota_recovery",{}).get(source,{})
    delay=max(quota_wait(now,events,adapter.policy.limits),recovery_wait(now,recovery))
    return now,max(delay,(blocked-now).total_seconds()) if blocked else delay

def reserve(adapter,kind,*,require_enabled=True,timeout=None):
    import os
    start=time.monotonic()
    deadline=os.getenv("PSADMIN_MANUAL_DEADLINE")
    if deadline:
        remaining=float(deadline)-time.time()
        if remaining<=0:
            raise SafeError("manual collection time limit")
        timeout=remaining if timeout is None else min(timeout,remaining)
    if kind.startswith("secondary_") and timeout!=0:
        try:
            with point_priority(timeout,adapter.key):
                result=_reserve(adapter,kind,require_enabled,timeout,start)
                return _reserve_shared(adapter,result,timeout,start)
        except DatabaseError as exc:
            raise SafeError("priority quota reservation unavailable") from exc
    result=_reserve(adapter,kind,require_enabled,timeout,start)
    return _reserve_shared(adapter,result,timeout,start)


def _reserve_shared(adapter,result,timeout,start):
    if adapter.key=="eis":
        from . import intake_shared_budget
        remaining=None if timeout is None else timeout-(time.monotonic()-start)
        if remaining is not None and remaining<=0:
            raise SafeError("quota busy; request deferred")
        intake_shared_budget.reserve(adapter.policy.limits,remaining)
        # Actual request start, not time spent in the common queue.
        if intake_shared_budget.path() is not None:
            result=dt.datetime.now(dt.timezone.utc)
    return result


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
                recovery=_controller(cursor).get("quota_recovery",{}).get(adapter.key,{})
                if recovery:
                    # Reserve the next slot atomically with the request receipt.
                    recovery={**recovery,"next_at":(now+dt.timedelta(seconds=recovery["interval"])).isoformat()}
                    _save_source(cursor,"quota_recovery",adapter.key,recovery)
                cursor.execute("INSERT INTO tender_selection_eisrequestreceipt (source,at,kind) VALUES (%s,%s,%s)",[adapter.key,now,kind])
                return now
        if timeout is not None and time.monotonic()-start+delay>=timeout:
            raise SafeError("quota busy; request deferred")
        time.sleep(min(delay,adapter.policy.poll_interval))

def block(adapter,retry_after=None,*,diagnostic=None,attempt_at=None):
    with quota_cursor(source=adapter.key) as cursor:
        now,delay=quota_state(cursor,adapter)
        explicit=retry_after is not None and str(retry_after).isdigit()
        adaptive=(diagnostic or {}).get("code")=="13"
        if adaptive:
            previous=_controller(cursor).get("quota_recovery",{}).get(adapter.key,{})
            recovery=rejected_recovery(adapter,now,previous,attempt_at)
            _save_source(cursor,"quota_recovery",adapter.key,recovery)
            delay=max(delay,recovery_wait(now,recovery))
        if explicit or not adaptive:
            # Preserve actual provider deadlines and the separate access-block
            # policy (code 34). A quota window is not a code-13 retry deadline.
            window=int(retry_after) if explicit else ((diagnostic or {}).get("window_seconds") or max((s for s,_ in adapter.policy.limits),default=adapter.policy.poll_interval))
            delay=max(delay,window)
            cursor.execute("DELETE FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind=%s",[adapter.key,QUOTA_BLOCK])
            cursor.execute("INSERT INTO tender_selection_eisrequestreceipt (source,at,kind) VALUES (%s,%s,%s)",[adapter.key,now+dt.timedelta(seconds=delay),QUOTA_BLOCK])
        if diagnostic is not None:
            cursor.execute("SELECT count(*) FILTER (WHERE at>%s),count(*) FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind<>%s AND at>%s AND at<=%s",
                [now-dt.timedelta(minutes=1),adapter.key,QUOTA_BLOCK,now-dt.timedelta(hours=1),now])
            minute,hour=cursor.fetchone()
            info={**diagnostic,"rejected_at":now.isoformat(),"blocked_until":(now+dt.timedelta(seconds=delay)).isoformat(),
                  "local_minute":minute,"local_hour":hour,"adaptive":adaptive,"explicit_retry_after":int(retry_after) if explicit else None}
            _save_source(cursor,"quota_rejections",adapter.key,info)
    if adapter.key=="eis":
        from . import intake_shared_budget
        intake_shared_budget.blocked(delay,recovery=recovery if adaptive and not explicit else None)

def success(adapter,attempt_at):
    if not isinstance(attempt_at,dt.datetime):
        return
    if adapter.key=="eis":
        from . import intake_shared_budget
        intake_shared_budget.accepted(attempt_at)
    with quota_cursor(source=adapter.key) as cursor:
        previous=_controller(cursor).get("quota_recovery",{}).get(adapter.key,{})
        if not previous:
            return
        cursor.execute("SELECT clock_timestamp()")
        now=cursor.fetchone()[0]
        recovery=accepted_recovery(now,previous,attempt_at)
        if recovery!=previous:
            # Do not bring the next slot forward past a newer reservation.
            if recovery and _timestamp(previous["next_at"])>attempt_at+dt.timedelta(seconds=previous["interval"]):
                recovery["next_at"]=previous["next_at"]
            _save_source(cursor,"quota_recovery",adapter.key,recovery)

def recover_legacy(adapter):
    """Replace only a positively identified old code-13 synthetic block."""
    with quota_cursor(source=adapter.key) as cursor:
        cfg=_controller(cursor)
        diagnostic=cfg.get("quota_rejections",{}).get(adapter.key,{})
        if diagnostic.get("code")!="13" or diagnostic.get("adaptive") or not diagnostic.get("blocked_until"):
            return
        until=_timestamp(diagnostic["blocked_until"])
        cursor.execute("SELECT max(at) FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind=%s",[adapter.key,QUOTA_BLOCK])
        if cursor.fetchone()[0]!=until:
            return
        rejected_at=_timestamp(diagnostic.get("rejected_at"))
        if not rejected_at:
            return
        recovery=rejected_recovery(adapter,rejected_at,{})
        _save_source(cursor,"quota_recovery",adapter.key,recovery)
        _save_source(cursor,"quota_rejections",adapter.key,{**diagnostic,"adaptive":True,"legacy_recalculated":True,"blocked_until":recovery["next_at"]})
        cursor.execute("DELETE FROM tender_selection_eisrequestreceipt WHERE source=%s AND kind=%s AND at=%s",[adapter.key,QUOTA_BLOCK,until])

def available(adapter,now):
    from .models import EisRequestReceipt,EisIntakeSettings
    recovery=EisIntakeSettings.load().controller.get("quota_recovery",{}).get(adapter.key,{})
    if recovery_wait(now,recovery)>0:
        return False
    rows=EisRequestReceipt.objects.filter(source=adapter.key)
    if rows.filter(kind=QUOTA_BLOCK,at__gt=now).exists():
        return False
    if not adapter.policy.limits:
        return True
    seconds=max(s for s,_ in adapter.policy.limits)
    events=list(rows.filter(at__gt=now-dt.timedelta(seconds=seconds),at__lte=now).exclude(kind=QUOTA_BLOCK).order_by("at").values_list("at",flat=True))
    return quota_wait(now,events,adapter.policy.limits)<=0
