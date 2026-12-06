"""EIS: retain the verified region/time/archive protocol and existing queue."""
from functools import lru_cache
from django.db.models import Q
from ..intake_registry import Setting, Policy
from ..eis_intake_rules import METHODS,region_directory
from ..eis_intake_transport import MINUTE_LIMIT,HOUR_LIMIT,POLL_INTERVAL

class Adapter:
    key="eis"
    label="ЕИС"
    default_selected=True
    policy=Policy(((60,MINUTE_LIMIT),(3600,HOUR_LIMIT)),POLL_INTERVAL,pressure_errors=("HTTP 429","HTTP 401","HTTP 403","EIS code 5","EIS code 13","EIS code 34","EIS code 35"))
    description="44-ФЗ. Регулярно — каждый доступный час; документы и протоколы не входят в массовый поиск."
    @lru_cache(maxsize=1)
    def settings(self):
        return (
            Setting("methods","Способы закупок 44-ФЗ","checkbox",[k for k,_ in METHODS],METHODS,True),
            Setting("regions","Регионы","disclosure",[],tuple((r["code"],r["name"]) for r in region_directory()),help="Пустой выбор — все регионы официального справочника."),
            Setting("window_days","Глубина первого обхода, суток","number",14,required=True,help="Регулярный сбор: каждый доступный час."),
        )
    def defaults(self):
        return {"laws":["fz44"],**{s.name:s.default for s in self.settings()}}
    def authorized(self,controller):
        # Global activation is already checked by the controller/ledger.
        return controller.get("authorized_sources",{}).get(self.key,True)
    def prepare(self,config,now):
        from ..eis_intake_controller import collection_directory,set_controller
        regions,origin,error=collection_directory(config.controller.get("directory"))
        set_controller(directory=regions,directory_source=origin,directory_error=error,directory_checked_at=now.isoformat())
        return regions
    def plan(self,config,scope,now,context,previous):
        from ..eis_intake_controller import plan,eligible_hour,schedule_index_repair
        from ..eis_intake_store import INDEX_PARSER_VERSION
        if config.controller.get("index_repair_version",0)<INDEX_PARSER_VERSION:
            schedule_index_repair()
        key=(eligible_hour(now),tuple(scope["methods"]),tuple(scope["regions"]),scope["window_days"])
        if key!=previous:
            after=previous[0] if previous and previous[1:]==key[1:] else None
            plan(config,now,context,after=after)
        return key
    def manual_plan(self,config,scope,at,context,previous):
        from copy import copy
        from ..eis_intake_controller import plan,plan_windows
        if previous is not None:
            return previous
        frozen=copy(config)
        frozen.started_at=at
        frozen.scope=scope
        plan(frozen,at,context)
        return plan_windows(at,at,scope["window_days"])
    def manual_cells(self,scope,context,windows):
        # Split daily archives may materialize individual hours. Include only
        # those days and the already eligible hours from this click.
        query=Q(pk__in=[])
        from datetime import timedelta
        for start,period in windows:
            if period=="day":
                query|=Q(window_start=start,period="day")|Q(window_start__gte=start,window_start__lt=start+timedelta(days=1),period="hour")
            else:
                query|=Q(window_start=start,period="hour")
        return self.cells(scope).filter(region__in=scope["regions"] or [r["code"] for r in context]).filter(query)
    def manual_next(self,scope,now,context,windows,attempted):
        return (self.manual_cells(scope,context,windows)
                .filter(Q(state="pending")|Q(state="retry",retry_at__lte=now))
                .exclude(pk__in=attempted).order_by("-window_start","period","pk").first())
    def cells(self,scope):
        from ..models import EisCollectionCell
        q=EisCollectionCell.objects.filter(source=self.key,document_type__in=scope["methods"])
        return q.filter(region__in=scope["regions"]) if scope["regions"] else q
    def next_task(self,scope,now,context):
        from ..eis_intake_controller import next_collection_cell
        return next_collection_cell(scope["regions"] or [r["code"] for r in context],scope["methods"],now)
    def claim(self,cell):
        if cell.error=="index parser repair":cell.stats={**cell.stats,"index_repair":True}
    def execute(self,cell,rule):
        from ..eis_intake_controller import process_cell
        return process_cell(cell,rule)
    def finish(self,cell,result):
        from ..eis_intake_controller import finish
        finish(cell,result)
    def recover(self,now):
        from ..models import EisCollectionCell
        EisCollectionCell.objects.filter(source=self.key,state="blocked",period="hour",error="EIS code 30").update(state="retry",retry_at=now)
    def fatal(self,result):
        return result.get("error") in ("HTTP 401","HTTP 403","EIS code 5","EIS code 35","EIS_TOKEN missing")
    def scope_query(self,query,scope):
        query=query.filter(law__in=scope["laws"],purchase_type__in=scope["methods"])
        return query.filter(region__in=[int(x) for x in scope["regions"]]) if scope["regions"] else query
    def accepts(self,facts,scope):
        return facts.get("law") in scope["laws"] and facts.get("purchase_type") in scope["methods"] and (not scope["regions"] or str(facts.get("region")).zfill(2) in scope["regions"])
    def status_description(self,scope):
        return f'44-ФЗ · {len(scope["regions"]) or len(region_directory())} регионов · {len(scope["methods"])} способов'
    def monitor_warning(self,controller):
        error=controller.get("directory_error")
        return f"Справочник ЕИС: последняя проверенная версия ({error}). Сбор не блокируется." if error else ""
    def legacy_report(self,config,values):
        # Preserve existing diagnostics/API during migration, not scheduler logic.
        return values
