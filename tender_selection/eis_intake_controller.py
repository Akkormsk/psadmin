"""Durable hourly/initial EIS controller. Operational entry point is closed by default."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timedelta, timezone as utc
from pathlib import Path
import ctypes
import gc
import json
import math
import os
import resource
import shutil
import tempfile
import threading
import time
import zipfile
from django.db import connections, transaction
from django.db.models import F, Q, Case, When, Value, IntegerField
from django.utils import timezone

from .models import EisIntakeSettings,EisCollectionCell,EisRequestReceipt,TenderHistory
from .eis_intake_rules import default_scope,default_rules,LocalFilter,region_directory,eis_selected
from .eis_intake_transport import Client,SafeError,parse,name,MINUTE_LIMIT,HOUR_LIMIT,POLL_INTERVAL,HOUR_LAG,TRANSPORT_TIMEOUT,quota_wait,QUOTA_BLOCK
from .eis_intake_store import notice_facts,observe,replay,prune_expired_index,INDEX_PARSER_VERSION

# A single XML tree at a time keeps decompression/parser peaks isolated even
# when many network requests are in flight. Archives are streamed to disk.
PARSE_LOCK=threading.Lock()
# Linux/glibc: free completely unused heap pages after archive processing.
# gc.collect alone frees Python objects, but does not guarantee that RSS drops.
try:
    _malloc_trim=ctypes.CDLL(None).malloc_trim
    _malloc_trim.argtypes=[ctypes.c_size_t]
    _malloc_trim.restype=ctypes.c_int
except (AttributeError,OSError):
    _malloc_trim=None

def release_archive_memory():
    # Called outside the archive/parser frame and outside DB transactions.
    # No parsed record, raw XML, ZIP or cursor is deliberately retained.
    connections.close_all()
    with PARSE_LOCK:
        gc.collect()
        if _malloc_trim is not None:
            _malloc_trim(0)


def eligible_hour(now):
    return (now.astimezone(utc.utc)-HOUR_LAG-timedelta(microseconds=1)).replace(minute=0,second=0,microsecond=0)

def plan_windows(started,now,days):
    first_hour=eligible_hour(started)
    last_hour=eligible_hour(now)
    midnight=first_hour.replace(hour=0)
    start=midnight-timedelta(days=days)
    result=[]
    for i in range(days):
        result.append((start+timedelta(days=i),"day"))
    while midnight<=last_hour:
        result.append((midnight,"hour"))
        midnight+=timedelta(hours=1)
    return result

def plan(config,now,regions,after=None):
    scope={**default_scope(),**config.scope}
    codes=scope["regions"] or [r["code"] for r in regions]
    allowed={r["code"] for r in regions}
    if not set(codes)<=allowed:
        raise SafeError("selected region absent from official directory")
    from .eis_intake_rules import METHODS
    if scope["laws"]!=["fz44"] or not scope["methods"] or not set(scope["methods"])<={k for k,_ in METHODS}:
        raise SafeError("unverified law or document type")
    windows=plan_windows(config.started_at,now,scope["window_days"])
    if after is not None:
        windows=[w for w in windows if w[0]>after]
    if not windows:
        return
    # Only materialize missing combinations for current scope; successful cells
    # are never rerun simply because a word preset changed.
    # A restart may cover many months: only one period's combinations in memory.
    for start,period in windows:
        existing=set(EisCollectionCell.objects.filter(window_start=start,period=period,region__in=codes,document_type__in=scope["methods"]).values_list("region","document_type"))
        batch=[EisCollectionCell(window_start=start,period=period,region=region,document_type=target)
               for region in codes for target in scope["methods"] if (region,target) not in existing]
        EisCollectionCell.objects.bulk_create(batch,ignore_conflicts=True)

def read_int(path):
    try:
        return int(Path(path).read_text().strip())
    except (OSError,ValueError):
        return None

def host_available():
    try:
        return int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:")))*1024
    except (OSError,ValueError,StopIteration):
        return None

def resources():
    used=read_int("/sys/fs/cgroup/memory.current")
    limit=read_int("/sys/fs/cgroup/memory.max")
    if used is None:
        used=read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if limit is None:
        limit=read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    headroom=[x for x in (host_available(),limit-used if limit is not None and used is not None else None) if x is not None]
    # Current resident memory rather than the process lifetime peak.
    try:
        rss=int(Path("/proc/self/statm").read_text().split()[1])*os.sysconf("SC_PAGE_SIZE")
    except (OSError,ValueError,IndexError):
        rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024
    try:
        cpu_busy=os.getloadavg()[0]>=len(os.sched_getaffinity(0))
    except (OSError,AttributeError):
        cpu_busy=False
    return {"memory_used":used or rss,"headroom":min(headroom) if headroom else None,
            "rss_mb":round(rss/1024**2,1),"cpu_busy":cpu_busy,
            "disk_free":shutil.disk_usage(tempfile.gettempdir()).free}

def database_capacity():
    # The server's actual PostgreSQL connection capacity, not an arbitrary
    # worker count. Reserved PostgreSQL connections are excluded.
    with connections["default"].cursor() as c:
        c.execute("SELECT current_setting('max_connections')::int, current_setting('superuser_reserved_connections')::int, "
                  "(SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend')")
        maximum,reserved,used=c.fetchone()
    return max(0,maximum-reserved-used)

class Adaptive:
    """Estimate quota-compatible concurrency from the whole observed mix.
    Fast empty responses must not reset the concurrency of slow archive tasks.
    Resource and provider pressure, not one successful sample, drives decreases.
    """
    def __init__(self, ceiling):
        self.target=1
        self.ceiling=max(1,ceiling)
        self.memory_per_task=os.sysconf("SC_PAGE_SIZE")
        self.baseline=resources()["memory_used"]
        self.last_peak=self.baseline
        self.samples=0
        self.elapsed=0.0
        self.calls=0

    def sample(self,active,pressure):
        used=pressure["memory_used"]
        self.last_peak=max(self.last_peak,used)
        if active:
            self.memory_per_task=max(self.memory_per_task,math.ceil(max(0,used-self.baseline)/active))
        else:
            self.baseline=used
            self.memory_per_task=max(os.sysconf("SC_PAGE_SIZE"),math.ceil(self.memory_per_task/2))

    def adjust(self,result,active,pressure):
        self.sample(active,pressure)
        error=result.get("error","")
        headroom=pressure["headroom"]
        if not error and result.get("requests",0):
            self.samples+=1
            self.elapsed+=result.get("elapsed",0)
            self.calls+=result["requests"]
        # A too-recent EIS period (30) is a scheduling issue, not load pressure.
        # Quota or access blocks and explicit resource failures reduce parallelism.
        severe=error in ("HTTP 429","HTTP 401","HTTP 403","EIS code 5","EIS code 13","EIS code 34","EIS code 35","insufficient temporary disk","insufficient memory for XML")
        if severe or pressure["cpu_busy"] or (headroom is not None and headroom<=self.memory_per_task):
            self.target=max(1,self.target//2)
        elif not error:
            rate=min(MINUTE_LIMIT/60,HOUR_LIMIT/3600)
            desired=max(1,math.ceil(rate*self.elapsed/max(1,self.calls)))
            capacity=self.ceiling if headroom is None else active+int(headroom//self.memory_per_task)
            # Grow toward measured demand. Do not collapse after an empty reply:
            # excess requests are already serialized by the rolling quota ledger.
            self.target=max(1,min(max(self.target,min(self.target+1,desired)),capacity,self.ceiling))
        return self.target

    def allowed(self,active,pressure=None,db_slots=None):
        r=pressure or resources()
        self.sample(active,r)
        if r["cpu_busy"] or r.get("disk_free",0)<=0:
            return False
        if r["headroom"] is None or r["headroom"]<=self.memory_per_task:
            return False
        slots=database_capacity() if db_slots is None else db_slots
        return active<self.target and active<slots


def set_controller(**values):
    with transaction.atomic():
        cfg=EisIntakeSettings.objects.select_for_update().get(pk=1)
        cfg.controller={**cfg.controller,**values}
        cfg.save(update_fields=["controller"])

def scan_xml(member,info,cell,rule,counts):
    # A dedicated frame prevents the previous XML tree and payload from
    # surviving into the next member (or nested ZIP). Clear even on failure.
    with PARSE_LOCK:
        headroom=resources()["headroom"]
        if headroom is not None and info.file_size>=headroom:
            raise SafeError("insufficient memory for XML")
        root=parse(member.read())
        try:
            found=False
            for node in root.iter():
                if name(node)!=cell.document_type:
                    continue
                found=True
                facts,payload=notice_facts(node,cell.region)
                counts[observe(facts,payload,rule)]+=1
                counts["notices"]+=1
                del facts,payload
            if not found:
                raise SafeError("XML without requested notice type")
            counts["xml"]+=1
        finally:
            root.clear()

def scan_archive(file,cell,rule,counts):
    with zipfile.ZipFile(file) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            with archive.open(info) as member:
                if info.filename.lower().endswith(".zip"):
                    with tempfile.TemporaryFile() as nested:
                        while chunk:=member.read(1024*1024):
                            if shutil.disk_usage(tempfile.gettempdir()).free<=len(chunk):
                                raise SafeError("insufficient temporary disk")
                            nested.write(chunk)
                        nested.seek(0)
                        scan_archive(nested,cell,rule,counts)
                elif info.filename.lower().endswith(".xml"):
                    scan_xml(member,info,cell,rule,counts)
                else:
                    # Drain to verify the ZIP CRC without saving non-XML data.
                    while member.read(1024*1024):
                        pass
    return counts

def process_cell(cell,rule,client_factory=Client):
    start=time.monotonic()
    counts=Counter()
    error=""
    def reserve(kind):
        from .eis_intake_transport import acquire
        acquire(kind)
        counts["requests"]+=1
    try:
        client=client_factory(reserve=reserve)
        request_id,manifest=client.manifest(cell.region,cell.window_start.astimezone(utc.utc),cell.period,cell.document_type)
        for url in manifest.values():
            try:
                with tempfile.TemporaryFile() as tmp:
                    counts["bytes"]+=client.download(url,request_id,tmp)
                    scan_archive(tmp,cell,rule,counts)
                    counts["archives"]+=1
            finally:
                # The ZIP file and parser frames are already closed, even on
                # exceptions. Give the released heap pages back to the host.
                before=resources()["rss_mb"]
                release_archive_memory()
                after=resources()["rss_mb"]
                counts["archive_memory_samples"]+=1
                counts["archive_rss_before_mb"]=before
                counts["archive_rss_after_mb"]=after
                counts["archive_rss_released_mb"]+=max(0,round(before-after,1))
        if manifest and not counts["notices"]:
            raise SafeError("nonempty manifest without notices")
    except Exception as exc:
        error=str(exc) if isinstance(exc,SafeError) else type(exc).__name__
    finally:
        release_archive_memory()
    return {**counts,"elapsed":round(time.monotonic()-start,3),"error":error}

def finish(cell,result):
    error=result.get("error","")
    now=timezone.now()
    cell.attempts+=1
    repair=cell.error=="index parser repair" or cell.stats.get("index_repair",False)
    cell.error=error[:160]
    cell.stats={k:v for k,v in result.items() if k!="error"}
    if error and repair:
        cell.stats["index_repair"]=True
    if not error:
        cell.state="done"
        cell.finished_at=now
    elif error in ("HTTP 401","HTTP 403","EIS code 5","EIS code 35","EIS code 27","EIS code 28","EIS code 31"):
        cell.state="blocked"
    elif cell.period=="hour" and error=="EIS code 30":
        # EIS explicitly says this hour is too recent. It is NOT a permanent
        # error: retry when the provider's eligibility window has moved.
        cell.state="retry"
        cell.retry_at=max(cell.window_start+HOUR_LAG+timedelta(microseconds=1),
                          now+timedelta(seconds=min(3600,max(POLL_INTERVAL,result["elapsed"])*2**min(cell.attempts-1,10))))
    elif cell.period=="day" and error in ("EIS code 32","EIS code 33"):
        # Provider explicitly rejected a daily window; split, track every hour.
        cell.state="split"
        EisCollectionCell.objects.bulk_create([EisCollectionCell(window_start=cell.window_start+timedelta(hours=h),
            period="hour",region=cell.region,document_type=cell.document_type) for h in range(24)],ignore_conflicts=True)
    else:
        cell.state="retry"
        # Failure backoff derives from observed duration/documented polling,
        # bounded by the official quota window, never an unconditional pause.
        delay=min(3600,max(POLL_INTERVAL,result["elapsed"])*2**min(cell.attempts-1,10))
        cell.retry_at=now+timedelta(seconds=delay)
    cell.save(update_fields=["state","attempts","error","stats","finished_at","retry_at"])

def official_directory():
    # No refresh before explicit start. Public GET does not carry the PMD token.
    from html.parser import HTMLParser
    from urllib.request import Request,build_opener
    from .eis_intake_transport import NoRedirect
    snapshot=json.loads(Path(__file__).with_name("eis_regions.json").read_text(encoding="utf-8"))
    class Parser(HTMLParser):
        def __init__(self):
            super().__init__();self.current=None;self.rows=[]
        def handle_starttag(self,tag,attrs):
            if tag=="li":
                a=dict(attrs);v=a.get("id","")
                self.current=[v[:2],[]] if len(v)==11 and v.isdigit() and v[2:]=="0"*9 else None
        def handle_data(self,data):
            if self.current:self.current[1].append(data)
        def handle_endtag(self,tag):
            if tag=="li" and self.current:
                code,parts=self.current
                name_=" ".join("".join(parts).split())
                if code!="00" and name_:self.rows.append({"code":code,"name":name_})
                self.current=None
    with build_opener(NoRedirect()).open(Request(snapshot["source"],headers={"User-Agent":"PSADMIN"}),timeout=TRANSPORT_TIMEOUT) as response:
        raw=response.read()
        charset=response.headers.get_content_charset() or "utf-8"
    parser=Parser();parser.feed(raw.decode(charset));parser.close()
    rows=sorted(parser.rows,key=lambda r:r["code"])
    codes=[r["code"] for r in rows]
    prior={r["code"] for r in snapshot["regions"]}
    if len(codes)!=len(set(codes)) or not prior<=set(codes):
        raise SafeError("official directory changed or incomplete; review required")
    return rows

def collection_directory(saved):
    """Try the official directory, but never stop intake on a refresh failure.
    Previously verified remote entries survive restarts; bundled official
    snapshot is the fallback if no valid saved directory exists.
    """
    from urllib.error import URLError
    baseline=region_directory()
    def valid(rows):
        if not isinstance(rows,list) or not rows:
            return False
        if any(not isinstance(r,dict) or not isinstance(r.get("code"),str)
               or len(r["code"])!=2 or not r["code"].isdigit() or r["code"]=="00"
               or not isinstance(r.get("name"),str) or not r["name"].strip() for r in rows):
            return False
        codes={r["code"] for r in rows}
        return len(codes)==len(rows) and {r["code"] for r in baseline}<=codes
    prior=saved if valid(saved) else baseline
    try:
        rows=official_directory()
        if not valid(rows) or not {r["code"] for r in prior}<={r["code"] for r in rows}:
            raise SafeError("official directory incomplete; review required")
        return rows,"live",""
    except (URLError,OSError,UnicodeError,ValueError,SafeError) as exc:
        detail=type(exc).__name__
        if getattr(exc,"code",None) is not None:
            detail+=" "+str(exc.code)
        return prior,"saved" if prior is saved else "snapshot",detail

@transaction.atomic
def schedule_index_repair():
    """One-time retry of nonempty completed cells in affected region/type pairs.
    The old index has no cell provenance, so replay those cells rather than
    guessing the EIS publication hour or making one request per notice.
    """
    cfg=EisIntakeSettings.objects.select_for_update().get(pk=1)
    if not cfg.enabled or cfg.controller.get("index_repair_version",0)>=INDEX_PARSER_VERSION:
        return 0
    bad=(TenderHistory.objects.filter(eis_observed_at__isnull=False,eis_index__has_key="item_names")
         .filter(Q(title="")|Q(eis_index__item_names=[]))
          .filter(Q(eis_index__parser_version__isnull=True)|~Q(eis_index__parser_version=INDEX_PARSER_VERSION))
         .values_list("region","purchase_type").distinct())
    pairs=list(bad.filter(purchase_type__in=cfg.scope.get("methods",default_scope()["methods"])))
    count=0
    for region,typ in pairs:
        count+=EisCollectionCell.objects.filter(region=str(region).zfill(2),document_type=typ,
            state="done",stats__notices__gt=0).update(state="retry",retry_at=timezone.now(),error="index parser repair")
    cfg.controller={**cfg.controller,"index_repair_version":INDEX_PARSER_VERSION,"index_repair_cells":count}
    cfg.save(update_fields=["controller"])
    return count

def next_collection_cell(codes,methods,now):
    # Current eligible hour, one-time index repair, then historical backlog.
    return (EisCollectionCell.objects.filter(region__in=codes,document_type__in=methods)
            .filter(Q(state="pending")|Q(state="retry",retry_at__lte=now))
            .annotate(queue_priority=Case(
                When(window_start=eligible_hour(now),period="hour",then=Value(0)),
                When(Q(error="index parser repair")|Q(stats__index_repair=True),then=Value(1)),
                default=Value(2),output_field=IntegerField()))
            .order_by("queue_priority","-window_start","period","pk").first())

def run_controller(watch=True):
    # Single owner, independent of request quota; PostgreSQL advisory lock is
    # session-scoped. A restarted worker recovers interrupted cells.
    from django.db import connection
    if connection.vendor!="postgresql":
        raise SafeError("controller requires PostgreSQL")
    # Keep ownership on a dedicated DB session; request accounting closes
    # per-thread connections and never touches this one.
    with connection.cursor() as c:
        c.execute("SELECT pg_try_advisory_lock(hashtext(%s))",["psadmin-eis-intake"])
        if not c.fetchone()[0]:
            raise SafeError("controller already running")
    # The pool ceiling follows measured database capacity; the controller chooses
    # its actual concurrency below that physical resource constraint.
    adaptive=Adaptive(database_capacity())
    # Resume the learned workload mix after a deploy instead of repeatedly
    # starting with empty samples. Only successful cells are counted.
    for sample in EisCollectionCell.objects.filter(state="done").order_by("-finished_at").values_list("stats",flat=True).iterator(chunk_size=200):
        if sample.get("requests",0):
            adaptive.samples+=1
            adaptive.elapsed+=sample.get("elapsed",0)
            adaptive.calls+=sample["requests"]
    regions=None
    planned=None
    replayed=None
    pruned_hour=None
    futures={}
    try:
        EisCollectionCell.objects.filter(state="running").update(state="retry",retry_at=timezone.now(),error="interrupted")
        EisCollectionCell.objects.filter(state="blocked",period="hour",error="EIS code 30").update(state="retry",retry_at=timezone.now())
        with ThreadPoolExecutor(max_workers=adaptive.ceiling,thread_name_prefix="eis") as pool:
            while True:
                for future in [f for f in futures if f.done()]:
                    cell=futures.pop(future)
                    result=future.result()
                    finish(cell,result)
                    adaptive.adjust(result,len(futures)+1,resources())
                    if result.get("error") in ("HTTP 401","HTTP 403","EIS code 5","EIS code 35","EIS_TOKEN missing"):
                        EisIntakeSettings.objects.filter(pk=1).update(enabled=False)
                        set_controller(message="ЕИС отклонила доступ; сбор остановлен")
                cfg=EisIntakeSettings.load()
                now=timezone.now()
                if not cfg.enabled or not eis_selected(cfg.scope):
                    planned=None
                    replayed=None
                    set_controller(message="ЕИС не выбран" if not eis_selected(cfg.scope) else "Сбор выключен — ожидает команды",in_flight=len(futures),rss_mb=resources()["rss_mb"])
                    if not watch:return
                    time.sleep(POLL_INTERVAL)
                    continue
                if cfg.controller.get("index_repair_version",0)<INDEX_PARSER_VERSION:
                    schedule_index_repair()
                if cfg.started_at is None:
                    cfg.started_at=now
                    cfg.save(update_fields=["started_at"])
                if regions is None:
                    regions,origin,error=collection_directory(cfg.controller.get("directory"))
                    set_controller(directory=regions,directory_source=origin,directory_error=error,
                                   directory_checked_at=timezone.now().isoformat())
                scope={**default_scope(),**cfg.scope}
                rule=LocalFilter({**default_rules(),**cfg.rules})
                key=(eligible_hour(now),json.dumps(scope,sort_keys=True))
                # Cleanup belongs to the normal hourly cycle, not a separate job.
                # On restart, catch up expired indices once before local replay.
                if pruned_hour!=key[0]:
                    prune_expired_index(now)
                    pruned_hour=key[0]
                if planned!=key:
                    plan(cfg,now,regions,after=planned[0] if planned and planned[1]==key[1] else None)
                    planned=key
                if replayed!=(rule.version,key[1]):
                    replay(rule,scope)
                    replayed=(rule.version,key[1])
                if not EisIntakeSettings.objects.filter(pk=1,enabled=True).exists():
                    continue
                codes=scope["regions"] or [r["code"] for r in regions]
                # Do not fill the worker pool with requests waiting for exhausted quota.
                # Resource sampling remains active even if no task has finished.
                # No new cells are started while the known quota is exhausted.
                # Existing work still resumes through the shared request ledger.
                recent=EisRequestReceipt.objects.filter(at__gt=now-timedelta(hours=1),at__lte=now).exclude(kind=QUOTA_BLOCK).order_by("at").values_list("at",flat=True)
                available=not EisRequestReceipt.objects.filter(kind=QUOTA_BLOCK,at__gt=now).exists() and quota_wait(now,list(recent))<=0
                while available and adaptive.allowed(len(futures)):
                    cell=next_collection_cell(codes,scope["methods"],now)
                    if cell is None:break
                    if cell.error=="index parser repair":
                        cell.stats={**cell.stats,"index_repair":True}
                    cell.state="running";cell.save(update_fields=["state","stats"])
                    futures[pool.submit(process_cell,cell,rule)]=cell
                set_controller(message="Сбор работает" if futures else "Ожидание доступных периодов / квоты / ресурсов",
                    in_flight=len(futures),parallelism=adaptive.target,rss_mb=resources()["rss_mb"],updated_at=now.isoformat())
                # Delete quota receipts only after they can no longer affect any
                # rolling quota. Per-cell aggregate statistics remain.
                EisRequestReceipt.objects.filter(at__lt=now-timedelta(hours=1)).delete()
                if futures:
                    wait(list(futures),timeout=POLL_INTERVAL,return_when=FIRST_COMPLETED)
                elif not watch:
                    return
                else:
                    time.sleep(POLL_INTERVAL)
    finally:
        with connection.cursor() as c:
            c.execute("SELECT pg_advisory_unlock(hashtext(%s))",["psadmin-eis-intake"])
