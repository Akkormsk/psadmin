"""EAT rich list adapter: current + planned sessions, then targeted details.

The list has no verified publication date, law or OKPD2. Those are not fabricated.
A single resumable upstream request is handled at a time until quotas are verified.
"""
from collections import Counter
from datetime import timedelta
from decimal import Decimal
import hashlib,json,os,time,uuid
from urllib.parse import urlsplit
from django.db.models import Q
from django.utils import timezone
from ..intake_registry import Setting,Policy
from ..intake_quota import reserve,SafeError
from .. import eat_api

def valid_url(value):
    u=urlsplit(value)
    return value if u.scheme=="https" and u.hostname=="agregatoreat.ru" and not u.username and not u.password else ""

def list_facts(row):
    v=eat_api._value
    number=v(row,"regNumber")
    if not number or len(number)>40:
        raise SafeError("EAT row without valid number")
    price=eat_api._price(v(row,"contractSum"))
    if price is not None and (not price.is_finite() or price<0 or price>=Decimal("100000000000000")):price=None
    specs=next((x for x in row if eat_api._local(x.tag)=="specifications"),None)
    items=[]
    if specs is not None:
        for x in specs.iter():
            if eat_api._local(x.tag)=="item":
                names=list(dict.fromkeys(n for n in (v(x,"fullName"),v(x,"shortName")) if n))
                if names:items.append(" — ".join(names))
    categories=sorted({v(x,"code") for x in row if eat_api._local(x.tag)=="catalogCategoryRef" and v(x,"code")})
    region=v(row,"deliveryRegion")
    facts={"source":"eat","law":"unknown","number":number,"title":v(row,"regName"),"item_names":items,
           "price":str(price) if price is not None else None,"deadline":eat_api._datetime(v(row,"expireTime")),
           "published":None,"revision":0,"region":int(region) if region.isdigit() and 0<int(region)<100 else None,
           "purchase_type":"eatSession","okpd2":[],"customer_inn":"","url":valid_url(v(row,"url")),
           "needs_details":True,"provider_data":{"categories":categories,"state":v(row,"state"),"session_start":v(row,"startTime"),"present":True}}
    # Only fields that affect search/admission and schedule, not changing best bid.
    facts["fingerprint"]=hashlib.sha256(json.dumps(facts,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
    return facts

class Adapter:
    key="eat"
    label="ЕАТ «Берёзка»"
    default_selected=False
    # 60 s is the documented interval between processing-result checks, NOT
    # a documented minute quota. Unknown throughput is deliberately serial.
    policy=Policy((),60,serial_until_verified=True)
    description="Полный список действующих и запланированных сессий. Закон и ОКПД2 уточняются только у подходящих закупок. Исторический режим не подтверждён."
    def settings(self):
        return (Setting("eat_laws","Законы закупок","checkbox",["fz44"],(("fz44","44-ФЗ"),("fz223","223-ФЗ")),True),)
    def defaults(self):
        return {s.name:s.default for s in self.settings()}
    def authorized(self,controller):
        return bool(controller.get("authorized_sources",{}).get(self.key,False))
    def prepare(self,config,now):
        if not os.getenv("EAT_API_TOKEN") or not os.getenv("EAT_EXT_SYSTEM"):
            raise SafeError("EAT credentials missing")
        return None
    def cells(self,scope):
        from ..models import EisCollectionCell
        return EisCollectionCell.objects.filter(source=self.key)
    def recover(self,now):
        pass
    def scope_query(self,query,scope):
        return query.filter(law__in=[*scope["eat_laws"],"unknown"]).exclude(eis_index__provider_data__present=False)
    def accepts(self,facts,scope):
        return facts.get("law") in [*scope["eat_laws"],"unknown"] and facts.get("provider_data",{}).get("present",True)
    def status_description(self,scope):
        return "Действующие и запланированные сессии · закон уточняется по деталям"
    def legacy_report(self,config,values):
        return {}
    def fatal(self,result):
        error=result.get("error","")
        return error.startswith(("EAT HTTP 401","EAT HTTP 403")) or error=="EAT credentials missing"
    def claim(self,cell):
        pass
    def plan(self,config,scope,now,context,previous):
        from ..models import EisCollectionCell,TenderHistory
        cells=self.cells(scope)
        last=cells.filter(period="snap").order_by("-window_start").first()
        # Freshness policy: one snapshot in flight; next start no sooner than
        # its actual round-trip / one documented poll interval. No history claims.
        if last is None or (last.state=="done" and now>=max(last.finished_at or now,last.window_start+timedelta(seconds=self.policy.poll_interval))):
            cells.create(source=self.key,window_start=now,period="snap",region="",document_type="list")
        self._plan_details(scope,now)
        return None
    def _plan_details(self,scope,now):
        from ..models import TenderHistory
        cells=self.cells(scope)
        ids=[]
        # Only records passing the common preliminary filter need details.
        candidates=TenderHistory.objects.filter(source=self.key,reason_code="needs_details",tender__isnull=True,
            eis_index__needs_details=True,collecting_finished_at__gt=now).exclude(eis_index__provider_data__present=False)
        for row in candidates.only("pk","eis_observed_at","eis_index").iterator(chunk_size=200):
            fp=row.eis_index.get("fingerprint")
            if not fp:continue
            cell,created=cells.get_or_create(source=self.key,window_start=row.eis_observed_at,period="info",region="",document_type=str(row.pk),
                defaults={"stats":{"fingerprint":fp}})
            if not created and cell.state in ("done","blocked") and (cell.stats.get("fingerprint")!=fp or cell.stats.get("stale")):
                cell.state="pending";cell.stats={"fingerprint":fp};cell.error="";cell.retry_at=None
                cell.save(update_fields=["state","stats","error","retry_at"])
            ids.append(cell.pk)
        return ids
    def manual_plan(self,config,scope,at,context,previous):
        cells=self.cells(scope)
        if previous is None:
            # Resume a pending snapshot if it exists; otherwise one fresh
            # list snapshot. Never schedule another list in this run.
            snapshot=cells.filter(period="snap",state__in=("pending","retry")).order_by("-window_start").first()
            if snapshot is None:
                snapshot=cells.create(source=self.key,window_start=at,period="snap",region="",document_type="list")
            outstanding=list(cells.filter(period="info",state="retry",stats__has_key="uid").values_list("pk",flat=True))
            previous={"snapshot":snapshot.pk,"details":outstanding,"expanded":False}
        if not previous["expanded"] and cells.filter(pk=previous["snapshot"],state="done").exists():
            previous={**previous,"details":list(set(previous["details"]+self._plan_details(scope,timezone.now()))),"expanded":True}
        return previous
    def manual_cells(self,scope,context,plan):
        return self.cells(scope).filter(pk__in=[plan["snapshot"],*plan["details"]])
    def manual_next(self,scope,now,context,plan,attempted):
        all_cells=self.manual_cells(scope,context,plan)
        qs=all_cells.filter(Q(state="pending")|Q(state="retry",retry_at__lte=now)).exclude(pk__in=attempted)
        outstanding=all_cells.filter(state__in=("retry","running"),stats__has_key="uid").first()
        if outstanding:
            return qs.filter(pk=outstanding.pk).first()
        return qs.filter(period="snap").first() or qs.filter(period="info").order_by("window_start","pk").first()
    def next_task(self,scope,now,context):
        all_cells=self.cells(scope)
        qs=all_cells.filter(Q(state="pending")|Q(state="retry",retry_at__lte=now))
        # A provider with unknown quotas has only one outstanding upstream UID.
        # A pending poll does not occupy a thread or prevent other providers.
        outstanding=all_cells.filter(state__in=["retry","running"],stats__has_key="uid").first()
        if outstanding:
            return qs.filter(pk=outstanding.pk).first()
        snapshot=qs.filter(period="snap").order_by("window_start").first()
        detail=qs.filter(period="info").order_by("window_start","pk").first()
        if snapshot and detail:
            last=all_cells.filter(state="done").order_by("-finished_at").first()
            return detail if last and last.period=="snap" else snapshot
        return snapshot or detail
    def execute(self,cell,rule):
        from ..models import TenderHistory
        from ..eis_intake_store import observe,history_facts
        from ..intake_runtime import release_memory,PARSE_LOCK
        started=time.monotonic();counts=Counter()
        stats=cell.stats
        uid=stats.get("uid")
        fp=stats.get("fingerprint")
        result={"fingerprint":fp} if fp else {}
        try:
            row=None
            if cell.period=="info":
                row=TenderHistory.objects.filter(pk=int(cell.document_type),source=self.key,reason_code="needs_details",eis_index__fingerprint=fp).first()
                if row is None or (row.collecting_finished_at and row.collecting_finished_at<=timezone.now()):
                    return {**result,"elapsed":0,"requests":0,"stale":1,"error":""}
            token=os.getenv("EAT_API_TOKEN","");system=os.getenv("EAT_EXT_SYSTEM","")
            if not token or not system:raise SafeError("EAT credentials missing")
            def send(path,body):
                def take():
                    reserve(self,"primary_soap");counts["requests"]+=1
                return eat_api._send(path,body,token,reserve=take)
            if not uid:
                uid=str(uuid.uuid4())
                name="requestOrderList" if row is None else "requestOrderNotification"
                path="order/requestOrderList" if row is None else "order/orderNotification"
                initial=send(path,eat_api._xml_message(name,system,uid,order_number=row.purchase_number if row else None))
                if eat_api._local(initial.tag)!="responseConfirmation":raise SafeError("EAT missing confirmation")
                return {**result,**counts,"uid":uid,"waiting":True,"delay":0,"elapsed":time.monotonic()-started,"error":""}
            root=send("processingResult",eat_api._xml_message("requestProcessingResult",system,uid))
            state=eat_api._value(root,"ProcessingState").lower()
            if state in ("processing","queued"):
                return {**result,**counts,"uid":uid,"waiting":True,"delay":self.policy.poll_interval,"elapsed":time.monotonic()-started,"error":""}
            if state!="complete":raise SafeError("EAT processing returned "+(state or "unknown"))
            with PARSE_LOCK:
                if row is None:
                    if not any(eat_api._local(x.tag)=="orderNotificationList" for x in root.iter()) and not eat_api._orders(root):
                        raise SafeError("EAT response without list container")
                    orders=eat_api._orders(root)
                    seen=set()
                    for item in orders:
                        facts=list_facts(item);seen.add(facts["number"])
                        counts[observe(facts,None,rule)]+=1
                        counts["notices"]+=1
                    # A complete rich-list response may stop listing a session
                    # before the saved deadline. Do not admit it from stale data.
                    from django.db import transaction
                    with transaction.atomic():
                        missing=TenderHistory.objects.select_for_update().filter(source=self.key,tender__isnull=True,
                            decision_source="auto",eis_index__provider_data__present=True).exclude(purchase_number__in=seen)
                        for old in missing.iterator(chunk_size=200):
                            old.eis_index={**old.eis_index,"provider_data":{**old.eis_index.get("provider_data",{}),"present":False}}
                            old.rule_version="";old.filtered_out=True;old.reason_code="source_unavailable"
                            old.reason_text="Не присутствует в последнем полном списке источника"
                            old.save(update_fields=["eis_index","rule_version","filtered_out","reason_code","reason_text"])
                else:
                    if eat_api._value(root,"OrderNumber")!=row.purchase_number:raise SafeError("EAT detail number mismatch")
                    law=eat_api.legal_basis(root)
                    normalized=eat_api.normalized_notification(root)
                    facts=history_facts(row)
                    normalized["card"]["title"]=facts["title"]
                    normalized["card"]["eis_href"]=valid_url(normalized["card"].get("eis_href","")) or facts["url"]
                    # Retain the complete rich-list names when detail is incomplete.
                    items=normalized["card"].get("items") or []
                    if not law:raise SafeError("EAT legal basis not confirmed")
                    facts.update(law=law,needs_details=False,enrichment=True,okpd2=sorted({it["code"] for it in items if it.get("code")}),
                        customer_inn=normalized["card"].get("customer",{}).get("inn",""),url=normalized["card"]["eis_href"])
                    if not items:raise SafeError("EAT detail has no positions")
                    counts[observe(facts,normalized,rule)]+=1
                    counts["notices"]+=1
            root.clear()
            return {**result,**counts,"elapsed":time.monotonic()-started,"error":""}
        except Exception as exc:
            error=str(exc) if isinstance(exc,(SafeError,eat_api.EatError)) else type(exc).__name__
            return {**result,**counts,"elapsed":time.monotonic()-started,"error":error}
        finally:
            release_memory()
    def finish(self,cell,result):
        now=timezone.now()
        error=result.get("error","")
        prev=cell.stats
        stats={k:v for k,v in result.items() if k not in ("error","waiting","delay")}
        stats["requests"]=prev.get("requests",0)+result.get("requests",0)
        stats["elapsed"]=prev.get("elapsed",0)+result.get("elapsed",0)
        cell.stats=stats;cell.error=error[:160]
        if result.get("waiting"):
            cell.state="retry";cell.retry_at=now+timedelta(seconds=result["delay"])
        elif not error:
            cell.state="done";cell.finished_at=now;cell.retry_at=None
        else:
            cell.attempts+=1
            # Network errors do not imply that other providers should slow down.
            # Retry from a fresh request after observed/provider polling delay.
            cell.state="blocked" if self.fatal(result) else "retry"
            cell.retry_at=now+timedelta(seconds=max(self.policy.poll_interval,result.get("elapsed",0))*2**min(cell.attempts-1,8))
        cell.save(update_fields=["state","stats","error","attempts","finished_at","retry_at"])
