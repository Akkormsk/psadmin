"""Read-only, redacted live diagnostics of both environments."""
import json
from pathlib import Path
import subprocess


def docker(*args):
    return subprocess.check_output(["docker",*args],text=True).strip()


names=docker("ps","--format","{{.Names}}").splitlines()
print("Live container resources:",docker("stats","--no-stream","--format","{{.Name}} {{.CPUPerc}} {{.MemUsage}}",*names))
for name in ("psadmin-web-1","psadmin-test-test-web-1","psadmin-v2-test-web-1"):
    if name not in names:
        continue
    info=json.loads(docker("inspect",name))[0]
    print(json.dumps({"service":name,"health":info["State"].get("Health",{}).get("Status"),"restart_count":info["RestartCount"],
                      "flags":{k:v for k,v in (x.split("=",1) for x in info["Config"]["Env"] if "=" in x)
                       if k in ("MODULBANK_AUTOSYNC_ENABLED","OASIS_AUTOSYNC_ENABLED","TENDER_DISCOVERY_BACKGROUND_ENABLED","TENDER_AUTOPULL_ENABLED","TENDER_AUTOPULL_WEB_ENABLED","EIS_DIRECT_INTAKE","PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED")}},ensure_ascii=False))
probe="""
import json
from django.db.models import Count,Q
from tender_selection.models import Tender,TenderHistory,EisCollectionCell,EisIntakeSettings
from tenders.models import WorkBoard
from orders.models import OrderEstimate
cfg=EisIntakeSettings.objects.filter(pk=1).first()
print(json.dumps({
    "boards":[{"name":b.name,"cards":b.cards.count(),"columns":b.columns.count()} for b in WorkBoard.objects.order_by("pk")],
    "tenders":Tender.objects.count(),
    "working":Tender.objects.filter(Q(status=Tender.NEW,review=Tender.INTERESTING)|Q(status=Tender.PUSHED),archived_at__isnull=True).count(),
    "won":list(Tender.objects.filter(outcome_status=Tender.OUTCOME_WON).values("status").annotate(count=Count("pk"))),
    "order_estimates":OrderEstimate.objects.count(),
    "index_rows":TenderHistory.objects.exclude(eis_index={}).count(),
    "queue":list(EisCollectionCell.objects.values("source","state").annotate(count=Count("pk"))),
    "enabled":cfg.enabled if cfg else None,
    "faults":sorted(cfg.controller.get("source_faults",{})) if cfg else [],
},ensure_ascii=False))
"""
for name in ("psadmin-web-1","psadmin-test-test-web-1"):
    result=docker("exec","-e","PGOPTIONS=-c default_transaction_read_only=on",name,"python","manage.py","shell","--no-imports","-c",probe)
    print(name,result.splitlines()[-1])
    for version_file in ("/app/.release-sha","/app/.twin-version"):
        result=subprocess.run(["docker","exec",name,"cat",version_file],capture_output=True,text=True)
        if result.returncode==0:
            print(name,version_file,result.stdout.strip())
cron=subprocess.run(["crontab","-l"],capture_output=True,text=True).stdout
for job in ("backup.sh","autopull_tick","collect_price_stats"):
    lines=[l for l in cron.splitlines() if not l.lstrip().startswith("#") and job in l]
    print("Schedule",job,[l.split()[:5] for l in lines])
for filename in ("autopull.log","backup.log"):
    file=Path.home()/filename
    if file.is_file():
        from datetime import datetime,timezone
        with file.open("rb") as stream:
            stream.seek(max(0,file.stat().st_size-65536))
            tail=stream.read().decode(errors="replace").splitlines()
        print("Log summary",filename,json.dumps({"modified_at":datetime.fromtimestamp(file.stat().st_mtime,timezone.utc).isoformat(),
            "lines":len(tail),"exceptions":sum("Traceback" in line or " failed" in line for line in tail),
            "jobs":{job:sum("autopull: "+job in line for line in tail) for job in ("notifications","docs","outcomes","протоколы","сроки","уборка")},
            "backup_upload":any("uploaded" in line for line in tail)},ensure_ascii=False))
