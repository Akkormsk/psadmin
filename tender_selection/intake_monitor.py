"""One monitor contract for all registered sources; no external requests."""
from datetime import timedelta
from django.core.cache import cache
from django.db.models import Count,Q
from .intake_registry import adapters,selected
from .models import EisRequestReceipt
from .intake_quota import QUOTA_BLOCK,recovery_wait
import json

def source_card(adapter,config,scope,now):
    key=adapter.key
    def read():
        cells=adapter.cells(scope)
        states=dict(cells.values("state").annotate(n=Count("id")).values_list("state","n"))
        active=EisRequestReceipt.objects.filter(source=key,at__gt=now-timedelta(hours=1),at__lte=now).exclude(kind=QUOTA_BLOCK)
        quota=active.aggregate(hour=Count("pk"),minute=Count("pk",filter=Q(at__gt=now-timedelta(minutes=1))))
        last=cells.filter(state="done").order_by("-finished_at").values("finished_at","stats").first() or {}
        blocked=EisRequestReceipt.objects.filter(source=key,kind=QUOTA_BLOCK,at__gt=now).order_by("-at").values_list("at",flat=True).first()
        return states,quota,last,blocked
    cache_key="intake:monitor:v4:"+key+":"+json.dumps({s.name:scope.get(s.name) for s in adapter.settings()},sort_keys=True)
    import hashlib
    states,quota,last,blocked=cache.get_or_set(hashlib.sha256(cache_key.encode()).hexdigest(),read,timeout=5)
    controller=config.controller
    runtime=controller.get("providers",{}).get(key,{})
    limits=dict(adapter.policy.limits)
    metrics=[{"label":"За последние 60 секунд","value":quota["minute"],"limit":limits.get(60)},
             {"label":"За последние 60 минут","value":quota["hour"],"limit":limits.get(3600)},
             {"label":"Параллельных задач","value":runtime.get("in_flight",0)},
             {"label":"Память общего сборщика","value":runtime.get("rss_mb","—"),"suffix":" МБ" if runtime.get("rss_mb") is not None else ""}]
    fault=controller.get("source_faults",{}).get(key)
    rejection=controller.get("quota_rejections",{}).get(key,{})
    enabled=config.enabled and adapter.authorized(controller)
    state="Не выбран" if not selected(scope,key) else ("Ошибка доступа" if fault else ("Сбор разрешён" if enabled else "Ожидает разрешения"))
    warning=adapter.monitor_warning(controller) if hasattr(adapter,"monitor_warning") else ""
    if not adapter.policy.limits:
        warning=(warning+" " if warning else "")+"Лимит запросов не подтверждён; используется последовательное выполнение." if adapter.policy.serial_until_verified else warning
    recovery=controller.get("quota_recovery",{}).get(key,{})
    if blocked:
        from django.utils import timezone
        scope_label={"service":"общая квота сервиса","user":"квота пользователя","unknown":"область квоты не уточнена"}.get(rejection.get("scope"),"область квоты не уточнена")
        state="Ограничение API"
        warning=f"Ограничение до {timezone.localtime(blocked):%d.%m %H:%M:%S}; {scope_label}."+(" "+warning if warning else "")
        if rejection.get("reported_limit") is not None:
            warning+=f" Лимит из ответа: {rejection['reported_limit']}."
    elif recovery and enabled and not fault and selected(scope,key):
        state="Адаптация к ограничению API"
        scope_label={"service":"общая квота сервиса","user":"квота пользователя"}.get(rejection.get("scope"),"область квоты не уточнена")
        warning=f"Интервал обращений: {recovery['interval']:.1f} с; ожидание до следующего слота: {recovery_wait(now,recovery):.1f} с; {scope_label}."+((" "+warning) if warning else "")
    return {"key":key,"label":adapter.label,"state":state,"description":adapter.status_description(scope),"metrics":metrics,
            "progress":{"label":"Задачи сбора","done":states.get("done",0),"total":sum(states.values()),"details":f'Ожидают: {states.get("pending",0)} · В работе: {states.get("running",0)} · Повтор: {states.get("retry",0)} · Ошибки: {states.get("blocked",0)}'},
            "last_run":last.get("finished_at"),"message":fault or runtime.get("message",""),"warning":warning}

def source_cards(config,scope,now):
    return [source_card(a,config,scope,now) for a in adapters()]
