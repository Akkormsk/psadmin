"""One monitor contract for all registered sources; no external requests."""
from datetime import timedelta,datetime
from django.core.cache import cache
from django.db.models import Count,Q
from .intake_registry import adapters,selected
from .models import EisRequestReceipt
from .intake_quota import QUOTA_BLOCK,recovery_wait
import json

def source_card(adapter,config,scope,now):
    key=adapter.key
    controller=config.controller
    runtime=controller.get("providers",{}).get(key,{})
    outcome=runtime.get("last_result",{})
    def read():
        cells=adapter.cells(scope)
        states=dict(cells.values("state").annotate(n=Count("id")).values_list("state","n"))
        active=EisRequestReceipt.objects.filter(source=key,at__gt=now-timedelta(hours=1),at__lte=now).exclude(kind=QUOTA_BLOCK)
        quota=active.aggregate(hour=Count("pk"),minute=Count("pk",filter=Q(at__gt=now-timedelta(minutes=1))))
        last=cells.filter(state="done").order_by("-finished_at").values("finished_at","stats").first() or {}
        blocked=EisRequestReceipt.objects.filter(source=key,kind=QUOTA_BLOCK,at__gt=now).order_by("-at").values_list("at",flat=True).first()
        return states,quota,last,blocked
    cache_key="intake:monitor:v5:"+key+":"+json.dumps([{s.name:scope.get(s.name) for s in adapter.settings()},outcome.get("at"),runtime.get("in_flight")],sort_keys=True)
    import hashlib
    states,quota,last,blocked=cache.get_or_set(hashlib.sha256(cache_key.encode()).hexdigest(),read,timeout=5)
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
    if blocked and enabled and not fault and selected(scope,key):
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
    def timestamp(value):
        try:return datetime.fromisoformat(value) if value else None
        except (TypeError,ValueError):return None
    heartbeat=timestamp(runtime.get("updated_at"))
    last_result_at=timestamp(outcome.get("at"))
    last_error=runtime.get("runtime_error") or outcome.get("error") or ""
    error_label={"URLError":"Ошибка сети","TimeoutError":"Тайм-аут","ConnectionError":"Ошибка соединения","HTTP 429":"HTTP 429","EIS code 13":"Код 13"}.get(last_error,last_error)
    tone="normal"
    detail=""
    if not selected(scope,key) or not enabled:
        tone="neutral"
    elif fault:
        tone="error"
        detail=fault
    elif not heartbeat or now-heartbeat>timedelta(seconds=3*min(a.policy.poll_interval for a in adapters())):
        state="Нет свежих данных"
        tone="warning"
        detail="Контроллер пока не обновил состояние."
    elif blocked:
        tone="warning"
        detail=error_label or ("Код "+rejection["code"] if rejection.get("code") else "")
    elif recovery:
        tone="warning"
        detail=error_label or ("Код "+rejection["code"] if rejection.get("code") else "")
    elif last_error:
        state="Ошибка сети" if last_error in ("URLError","TimeoutError","ConnectionError") else "Ошибка сбора"
        tone="warning"
        detail=error_label if error_label!=state else last_error
    elif runtime.get("in_flight"):
        state="Сбор работает"
    elif outcome.get("waiting"):
        state="Ожидание ответа"
        tone="neutral"
    elif last_result_at:
        state="Штатная работа"
    else:
        state="Ожидание задач"
        tone="neutral"
    from .manual_collection import manual_environment,running
    if manual_environment() and not running() and selected(scope,key):
        manual=controller.get("manual_run",{})
        state="Последний обход завершён" if manual.get("state")=="done" else "Обход остановлен" if manual else "Ожидает нажатия «Обновить»"
        tone="warning" if manual.get("state") in ("partial","running") else "neutral"
        detail=manual.get("reason","") if manual.get("state")!="running" else "Предыдущий обход прерван."
    return {"key":key,"label":adapter.label,"state":state,"tone":tone,"detail":detail,"heartbeat":heartbeat,
            "last_result_at":last_result_at,"description":adapter.status_description(scope),"metrics":metrics,
            "progress":{"label":"Задачи сбора","done":states.get("done",0),"total":sum(states.values()),"details":f'Ожидают: {states.get("pending",0)} · В работе: {states.get("running",0)} · Повтор: {states.get("retry",0)} · Ошибки: {states.get("blocked",0)}'},
            "last_run":last.get("finished_at"),"message":"","warning":warning}

def source_cards(config,scope,now):
    return [source_card(a,config,scope,now) for a in adapters()]
