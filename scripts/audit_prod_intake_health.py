"""Read-only audit, no provider requests, cache writes or maintenance."""
import json
from datetime import timedelta
from django.db.models import Count, Max, Q
from django.utils import timezone
from tender_selection.models import EisIntakeSettings, EisCollectionCell, EisRequestReceipt, TenderHistory, Tender
from tender_selection.intake_registry import adapters
from tender_selection.eis_intake_rules import default_scope
from tender_selection.intake_runtime import database_capacity
now=timezone.now()
def emit(key,value):
    print(key,json.dumps(value,default=str,ensure_ascii=False),flush=True)
cfg=EisIntakeSettings.objects.get(pk=1)
scope={**default_scope(),**cfg.scope}
emit("GATES",{"now":now,"enabled":cfg.enabled,"sources":scope["sources"],"authorized":{a.key:a.authorized(cfg.controller) for a in adapters()},"min_price":cfg.rules.get("min_price"),"faults":cfg.controller.get("source_faults",{}),"db_slots":database_capacity()})
emit("PROVIDERS",cfg.controller.get("providers",{}))
emit("QUOTA",{"rejections":cfg.controller.get("quota_rejections",{}),"recovery":cfg.controller.get("quota_recovery",{}),"active_blocks":list(EisRequestReceipt.objects.filter(kind="quota_block",at__gt=now).values("source","at"))})
for a in adapters():
    cells=a.cells(scope)
    emit("SOURCE",{"key":a.key,"states":list(cells.values("state").annotate(n=Count("pk"))),"last_success":cells.filter(state="done").aggregate(last=Max("finished_at")),"done_5m":cells.filter(state="done",finished_at__gte=now-timedelta(minutes=5)).count(),"done_30m":cells.filter(state="done",finished_at__gte=now-timedelta(minutes=30)).count(),"recent_errors":list(cells.exclude(error="").filter(state__in=["retry","blocked","running"]).values("state","error").annotate(n=Count("pk")).order_by("-n")[:8]),"requests_1m":EisRequestReceipt.objects.filter(source=a.key,at__gt=now-timedelta(minutes=1),at__lte=now).exclude(kind="quota_block").count(),"requests_1h":EisRequestReceipt.objects.filter(source=a.key,at__gt=now-timedelta(hours=1),at__lte=now).exclude(kind="quota_block").count(),"limits":a.policy.limits})
    h=TenderHistory.objects.filter(source=a.key,eis_observed_at__isnull=False)
    emit("INDEX",{"source":a.key,**h.aggregate(total=Count("pk"),last=Max("eis_observed_at"),observed_5m=Count("pk",filter=Q(eis_observed_at__gte=now-timedelta(minutes=5))),observed_30m=Count("pk",filter=Q(eis_observed_at__gte=now-timedelta(minutes=30))),admitted=Count("pk",filter=Q(filter_snapshot__intake__admitted=True)),admitted_30m=Count("pk",filter=Q(eis_observed_at__gte=now-timedelta(minutes=30),filter_snapshot__intake__admitted=True)))})
    emit("CARDS",{"source":a.key,"created_30m":Tender.objects.filter(source=a.key,created_at__gte=now-timedelta(minutes=30)).count(),"incoming":Tender.objects.filter(source=a.key,status=Tender.NEW,review=Tender.UNREVIEWED).count()})

# One-off read-only PROD audit, no application deployment.
