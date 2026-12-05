"""Read-only status adapters for the common intake monitoring screen.

A provider registers one status reader returning the same presentation contract.
No network calls, no collection startup, no invented limits or statistics.
"""
from django.core.cache import cache
from .eis_intake_rules import SOURCES, eis_selected

def eis_card(config,scope,status):
    from .eis_intake_transport import MINUTE_LIMIT,HOUR_LIMIT
    controller=config.controller
    states=status["states"]
    selected=eis_selected(scope)
    return {
        "state":"ЕИС не выбран" if not selected else ("Сбор разрешён" if config.enabled else "Сбор выключен — ожидает команды"),
        "description":f'44-ФЗ · {status["region_count"]} регионов · {len(scope["methods"])} способов',
        "metrics":[
            {"label":"За последние 60 секунд","value":status["minute"],"limit":MINUTE_LIMIT},
            {"label":"За последние 60 минут","value":status["hour"],"limit":HOUR_LIMIT},
            {"label":"Параллельных задач","value":controller.get("in_flight","—")},
            {"label":"Память сборщика","value":controller.get("rss_mb","—"),"suffix":" МБ" if controller.get("rss_mb") is not None else ""},
        ],
        "progress":{"label":"Обработано комбинаций","done":status["done_cells"],"total":status["total_cells"],
                    "details":f'Ожидают: {states.get("pending",0)} · В работе: {states.get("running",0)} · Повтор: {states.get("retry",0)} · Ошибки: {states.get("blocked",0)}'},
        "message":controller.get("message",""),
        "warning":("Справочник ЕИС: используется последняя проверенная версия ("+controller["directory_error"]+"). Сбор не блокируется.") if controller.get("directory_error") else "",
    }

def eat_card(config,scope,status):
    from .models import PullRun
    def read():
        return PullRun.objects.filter(params__source="eat").order_by("-started_at").values(
            "started_at","finished_at","records_received","created_count","updated_count","ok","params").first() or {}
    last=cache.get_or_set("intake:monitor:eat:last:v1",read,timeout=5)
    selected="eat" in scope.get("sources",[])
    metrics=[]
    description="Данные ЕАТ будут доступны после подключения общего сборщика."
    if last:
        description="Последний запуск прежнего сборщика; это не статистика нового индекса."
        metrics=[{"label":"Получено записей","value":last["records_received"]},
                 {"label":"Создано карточек","value":last["created_count"]},
                 {"label":"Обновлено карточек","value":last["updated_count"]}]
    return {"state":"Ожидает подключения" if selected else "ЕАТ не выбран",
            "description":description,"metrics":metrics,"last_run":last.get("started_at"),
            "message":"Сбор ЕАТ через новый контроллер не запущен."}

READERS={"eis":eis_card,"eat":eat_card}

def source_cards(config,scope,status):
    cards=[]
    for key,label in SOURCES:
        reader=READERS.get(key)
        card=reader(config,scope,status) if reader else {"state":"Не подключён","metrics":[]}
        cards.append({"key":key,"label":label,**card})
    return cards
