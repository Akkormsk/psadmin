"""Universal, single-owner intake scheduler. No provider-specific conditions."""
from concurrent.futures import ThreadPoolExecutor,wait,FIRST_COMPLETED
from datetime import timedelta
import json
import time
from django.db import connection,transaction
from django.utils import timezone
from .models import EisIntakeSettings,EisCollectionCell,EisRequestReceipt
from .intake_registry import adapters,selected,scope_defaults,Policy
from .intake_quota import available,SafeError,recover_legacy
from .intake_runtime import Adaptive,database_capacity,resources
from .eis_intake_rules import LocalFilter,default_rules
from .eis_intake_store import replay,prune_expired_index,selection_version

def report(providers,active,adaptives,errors,config,now,outcomes=None):
    with transaction.atomic():
        cfg=EisIntakeSettings.objects.select_for_update().get(pk=1)
        old=cfg.controller
        state={}
        legacy={}
        for adapter in providers:
            key=adapter.key
            n=sum(1 for a,_ in active.values() if a.key==key)
            enabled=cfg.enabled and selected(cfg.scope,key) and adapter.authorized(old) and not old.get("source_faults",{}).get(key)
            message=errors.get(key) or ("Сбор работает" if n else ("Ожидание доступных задач / квоты / ресурсов" if enabled else "Сбор не разрешён"))
            values={"message":message,"in_flight":n,"parallelism":adaptives[key].target,"rss_mb":resources()["rss_mb"],"updated_at":now.isoformat()}
            values["runtime_error"]=str(errors.get(key) or "")[:160]
            if outcomes and key in outcomes:
                values["last_result"]=outcomes[key]
            state[key]={**old.get("providers",{}).get(key,{}),**values}
            legacy.update(adapter.legacy_report(cfg,values))
        cfg.controller={**old,**legacy,"providers":state}
        cfg.save(update_fields=["controller"])

def fault(adapter,error):
    with transaction.atomic():
        cfg=EisIntakeSettings.objects.select_for_update().get(pk=1)
        cfg.controller={**cfg.controller,"source_faults":{**cfg.controller.get("source_faults",{}),adapter.key:error}}
        cfg.save(update_fields=["controller"])

def run(watch=True, *, manual_at=None, manual_deadline=None, stop_requested=lambda: False):
    if manual_at is not None and (watch or manual_deadline is None):
        raise SafeError("manual collection requires a fixed deadline and no watch")
    if connection.vendor!="postgresql":
        raise SafeError("controller requires PostgreSQL")
    with connection.cursor() as c:
        # Retain same lock as the former EIS controller during rollout.
        c.execute("SELECT pg_try_advisory_lock(hashtext(%s))",["psadmin-eis-intake"])
        if not c.fetchone()[0]:raise SafeError("controller already running")
    providers=adapters()
    ceiling=max(1,database_capacity())
    adaptives={a.key:Adaptive(ceiling,a.policy) for a in providers}
    global_resources=Adaptive(ceiling,Policy())
    futures={};contexts={};planned={};replayed=None;errors={};outcomes={};pruned_hour=None
    manual=manual_at is not None
    attempted=set()
    initial=EisIntakeSettings.load()
    frozen=(initial.scope,initial.rules)
    frozen_scope={**scope_defaults(),**initial.scope}
    reason=""
    try:
        now=timezone.now()
        EisCollectionCell.objects.filter(state="running").update(state="retry",retry_at=now)
        for a in providers:
            recover_legacy(a)
            a.recover(now)
            for sample in EisCollectionCell.objects.filter(source=a.key,state="done").values_list("stats",flat=True).iterator(chunk_size=200):
                if sample.get("requests",0):
                    adaptive=adaptives[a.key];adaptive.samples+=1;adaptive.elapsed+=sample.get("elapsed",0);adaptive.calls+=sample["requests"]
        with ThreadPoolExecutor(max_workers=ceiling,thread_name_prefix="intake") as pool:
            while True:
                for f in [f for f in futures if f.done()]:
                    a,cell=futures.pop(f)
                    try:result=f.result()
                    except Exception as exc:result={"error":type(exc).__name__,"elapsed":0}
                    try:
                        a.finish(cell,result)
                    except Exception as exc:
                        # Keep a recoverable durable task, isolate one adapter's failure.
                        EisCollectionCell.objects.filter(pk=cell.pk).update(state="retry",retry_at=timezone.now()+timedelta(seconds=a.policy.poll_interval),error=type(exc).__name__)
                        errors[a.key]=type(exc).__name__
                        result={"error":type(exc).__name__,"elapsed":0}
                    if manual and not result.get("waiting"):
                        attempted.add(cell.pk)
                    outcomes[a.key]={"at":timezone.now().isoformat(),"error":str(result.get("error") or "")[:160],
                                     "waiting":bool(result.get("waiting"))}
                    adaptives[a.key].adjust(result,1+sum(1 for x,_ in futures.values() if x.key==a.key),resources())
                    if a.fatal(result):
                        fault(a,result.get("error","access rejected"))
                if watch and stop_requested():
                    if futures:
                        wait(list(futures),timeout=1,return_when=FIRST_COMPLETED)
                        continue
                    break
                cfg=EisIntakeSettings.load()
                now=timezone.now();scope={**scope_defaults(),**cfg.scope}
                if manual and (not cfg.enabled or (cfg.scope,cfg.rules)!=frozen or now>=manual_deadline):
                    reason="Настройки изменены или достигнут предел времени обхода"
                    if futures:
                        wait(list(futures),timeout=1,return_when=FIRST_COMPLETED)
                        continue
                    break
                rule=LocalFilter({**default_rules(),**cfg.rules})
                if cfg.enabled and not manual and cfg.started_at is None:
                    cfg.started_at=now;cfg.save(update_fields=["started_at"])
                if cfg.enabled and pruned_hour!=now.replace(minute=0,second=0,microsecond=0):
                    prune_expired_index(now);pruned_hour=now.replace(minute=0,second=0,microsecond=0)
                # The local selection is independent of provider network work.
                revision=(selection_version(rule,scope), cfg.enabled,
                          tuple(a.key for a in providers if a.authorized(cfg.controller)))
                if replayed!=revision:
                    try:
                        replay(rule,scope)
                        replayed=revision
                    except Exception:
                        # A failed local pass must not kill the source collector.
                        # Its unchanged revision makes the next cycle retry it.
                        import logging
                        logging.getLogger(__name__).exception("Local selection replay failed")
                enabled=[]
                for a in providers:
                    key=a.key
                    if not cfg.enabled or not selected(scope,key) or not a.authorized(cfg.controller) or cfg.controller.get("source_faults",{}).get(key):
                        planned.pop(key,None)
                        continue
                    try:
                        if key not in contexts:contexts[key]=a.prepare(cfg,now)
                        if manual:
                            planned[key]=a.manual_plan(cfg,scope,manual_at,contexts[key],planned.get(key))
                        else:
                            planned[key]=a.plan(cfg,scope,now,contexts[key],planned.get(key))
                        errors.pop(key,None);enabled.append(a)
                    except Exception as exc:
                        errors[key]=str(exc) if isinstance(exc,SafeError) else type(exc).__name__
                # Round-robin dispatch, independent provider budgets, one resource pool.
                while enabled and not (watch and stop_requested()):
                    progress=False
                    pressure=resources()
                    global_resources.sample(len(futures),pressure)
                    if (pressure["cpu_busy"] or pressure["disk_free"]<=0 or pressure["headroom"] is None or pressure["headroom"]<=global_resources.memory_per_task
                            or len(futures)>=ceiling or database_capacity()<=0):break
                    for a in enabled:
                        if watch and stop_requested():break
                        count=sum(1 for x,_ in futures.values() if x.key==a.key)
                        if len(futures)>=ceiling or not adaptives[a.key].allowed(count,db_slots=database_capacity()) or not available(a,now):continue
                        try:
                            cell=(a.manual_next(scope,now,contexts[a.key],planned[a.key],attempted)
                                  if manual else a.next_task(scope,now,contexts[a.key]))
                            if cell is None:continue
                            a.claim(cell)
                            cell.state="running";cell.save(update_fields=["state","stats"])
                            futures[pool.submit(a.execute,cell,rule)]=(a,cell)
                            progress=True
                        except Exception as exc:errors[a.key]=str(exc) if isinstance(exc,SafeError) else type(exc).__name__
                    if not progress:break
                report(providers,futures,adaptives,errors,cfg,now,outcomes)
                outcomes.clear()
                # Receipts retained for the longest known window or hourly monitoring.
                for a in providers:
                    keep=max([3600]+[s for s,_ in a.policy.limits])
                    EisRequestReceipt.objects.filter(source=a.key,at__lt=now-timedelta(seconds=keep)).delete()
                interval=min(a.policy.poll_interval for a in providers)
                if futures:wait(list(futures),timeout=interval,return_when=FIRST_COMPLETED)
                elif manual:
                    # A manual pass never adds a later interval or retries a failed
                    # cell endlessly. Poll an already accepted provider UID at
                    # its actual due time; wait for quota/resources only while
                    # the fixed plan has work which can still be attempted.
                    remaining=[]
                    for a in enabled:
                        cells=a.manual_cells(scope,contexts[a.key],planned[a.key])
                        remaining.append(cells.filter(state__in=("pending","retry")).exclude(pk__in=attempted))
                    if not any(q.exists() for q in remaining):
                        break
                    time.sleep(min(interval,max(0,(manual_deadline-now).total_seconds())))
                elif not watch:return
                else:time.sleep(interval)
        if manual:
            counts={"done":0,"incomplete":0}
            for a in providers:
                if not selected(frozen_scope,a.key):
                    continue
                if a.key not in planned:
                    counts["incomplete"]+=1
                    continue
                cells=a.manual_cells(frozen_scope,contexts[a.key],planned[a.key])
                counts["done"]+=cells.filter(state="done").count()
                counts["incomplete"]+=cells.exclude(state__in=("done","split")).count()
            return {**counts,"reason":reason or ("Не все участки завершены" if counts["incomplete"] else "")}
    finally:
        with connection.cursor() as c:c.execute("SELECT pg_advisory_unlock(hashtext(%s))",["psadmin-eis-intake"])
