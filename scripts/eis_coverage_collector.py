"""Standalone TEST-only EIS coverage collector; no application DB or AI."""
import argparse
import collections
import concurrent.futures as cf
import datetime as dt
import fcntl
from html.parser import HTMLParser
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.error import HTTPError
import zipfile
from xml.sax.saxutils import escape
import probe_eis_manifest as p

UTC = dt.timezone.utc
REGION_DIRECTORY_URL = "https://zakupki.gov.ru/epz/nsi/kladr/chooseRegion.html"
NSI_TYPES_CODE = "nsiDocumentTypes"
REQUESTS_PER_MINUTE = 80
REQUESTS_PER_HOUR = 3600
WORKERS = 16


class RegionOptions(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.options = []
        self.current = None
        self.tag_counts = collections.Counter()
        self.list_items = []
        self.current_item = None

    def finish_option(self):
        if self.current is not None:
            self.options.append((self.current["value"], "".join(self.current["name"]).strip()))
            self.current = None

    def handle_starttag(self, tag, attrs):
        self.tag_counts[tag.lower()] += 1
        if tag.lower() == "li":
            self.finish_list_item()
            self.current_item = {"attrs": dict(attrs), "text": []}
        if tag.lower() == "option":
            self.finish_option()
            self.current = {"value": dict(attrs).get("value", ""), "name": []}

    def handle_data(self, data):
        if self.current is not None:
            self.current["name"].append(data)
        if self.current_item is not None:
            self.current_item["text"].append(data)

    def finish_list_item(self):
        if self.current_item is not None:
            self.list_items.append((self.current_item["attrs"],
                                    " ".join("".join(self.current_item["text"]).split())))
            self.current_item = None

    def handle_endtag(self, tag):
        if tag.lower() in ("option", "select"):
            self.finish_option()
        if tag.lower() == "li":
            self.finish_list_item()

    def close(self):
        super().close()
        self.finish_option()
        self.finish_list_item()


def region_code(value):
    value = value.strip()
    if re.fullmatch(r"\d{1,2}", value):
        return value.zfill(2)
    if len(value) >= 4 and value.isdigit() and value[2:] == "0" * (len(value) - 2):
        return value[:2]
    raise ValueError("unrecognized region directory value")


def parse_regions(html):
    parser = RegionOptions()
    parser.feed(html)
    def normalized(entries):
        result = {}
        for raw_code, name in entries:
            if not raw_code or not name:
                continue
            try:
                code = region_code(raw_code)
            except ValueError:
                continue
            if code == "00":
                continue
            if code in result and result[code] != name:
                raise ValueError("conflicting duplicate region codes")
            result[code] = name
        return result
    result = normalized(parser.options)
    if len(result) < 80:
        result = normalized([(attrs.get("id", ""), name)
                             for attrs, name in parser.list_items])
    if len(result) < 80:
        raise ValueError(f"incomplete EIS region directory; parsed={len(result)} options={len(parser.options)} "
                         f"list_items={len(parser.list_items)} tags={dict(parser.tag_counts)} "
                         f"sample={parser.list_items[:8]}")
    return [{"code": code, "name": name} for code, name in sorted(result.items())]


def trusted_eis_url(url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname and
            (parts.hostname == "zakupki.gov.ru" or parts.hostname.endswith(".zakupki.gov.ru")) and
            not parts.username and not parts.password and parts.port in (None, 443))


def discover_regions(limiter):
    request = Request(REGION_DIRECTORY_URL, headers={"User-Agent": "psadmin-eis-coverage/1.0"})
    with limiter.open(request, "directory") as response:
        if response.geturl() != REGION_DIRECTORY_URL:
            raise p.SafeError("region directory redirect rejected")
        raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise p.SafeError("region directory exceeds size limit")
        charset = response.headers.get_content_charset() or "utf-8"
    return parse_regions(raw.decode(charset, errors="replace"))


def discover_types(limiter):
    p.paced_open = limiter.open
    p.emit = lambda **fields: None
    payload = ("<selectionParams><nsiCode44>" + NSI_TYPES_CODE +
               "</nsiCode44><nsiKind>all</nsiKind></selectionParams>")
    urls, error = call_nsi(payload, limiter)
    if error is not None:
        raise p.SafeError("EIS code " + error)
    if not urls or any(not trusted_eis_url(url) for url in urls):
        raise p.SafeError("invalid EIS NSI archive manifest")
    result = {}
    for url in urls:
        request = Request(url, headers={"individualPerson_token": p.TOKEN})
        with limiter.open(request, "download") as response:
            if not trusted_eis_url(response.geturl()):
                raise p.SafeError("NSI archive redirect rejected")
            with tempfile.TemporaryFile() as archive:
                while chunk := response.read(1024 * 1024):
                    archive.write(chunk)
                archive.seek(0)
                with zipfile.ZipFile(archive) as source:
                    for item in source.infolist():
                        if item.is_dir() or not item.filename.lower().endswith(".xml"):
                            continue
                        with source.open(item) as xml_file:
                            raw = xml_file.read()
                        for code, title in parse_public_priz_types(raw).items():
                            if code in result and result[code] != title:
                                raise p.SafeError("conflicting public PRIZ NSI entries")
                            result[code] = title
    if not result:
        raise p.SafeError("EIS returned no current public PRIZ document types")
    return [{"code": code, "name": result[code]} for code in sorted(result)]


def decode_nsi_response(raw, request_id):
    root = p.parse(raw)
    bodies = p.children(root, "Body")
    body_nodes = list(bodies[0]) if len(bodies) == 1 else []
    responses = [node for node in body_nodes if p.name(node) == "getNsiResponse"]
    if (root.tag != "{" + p.SOAP + "}Envelope" or len(bodies) != 1 or
            len(body_nodes) != 1 or len(responses) != 1 or
            responses[0].tag != "{" + p.WS + "}getNsiResponse"):
        raise p.SafeError("invalid EIS NSI response envelope")
    response = responses[0]
    if p.uid(p.val(p.one(response, "index"), "refId")) != p.uid(request_id):
        raise p.SafeError("EIS NSI response refId mismatch")
    errors = [node for node in response.iter() if p.name(node) == "errorInfo"]
    if len(errors) == 1:
        return [], p.error_code(errors[0])
    urls = [(node.text or "").strip() for node in response.iter() if p.name(node) == "archiveUrl"]
    if errors or not urls or any(not url for url in urls):
        codes = [(child.text or "").strip() for node in errors for child in node.iter()
                 if p.name(child) == "code"]
        codes = [code for code in codes if re.fullmatch(r"[0-9]{1,3}", code)]
        children = [p.name(node) for node in response]
        raise p.SafeError(f"invalid EIS NSI archive response; urls={len(urls)} errors={len(errors)} "
                          f"codes={codes} children={children[:12]}")
    return urls, None


def call_nsi(payload, limiter):
    request_id = str(uuid.uuid4())
    created = dt.datetime.now(UTC).isoformat(timespec="seconds")
    body = (f'<s:Envelope xmlns:s="{p.SOAP}" xmlns:w="{p.WS}">'
            f'<s:Header><individualPerson_token>{escape(p.TOKEN)}</individualPerson_token></s:Header>'
            f'<s:Body><w:getNsiRequest><index><id>{request_id}</id>'
            f'<createDateTime>{created}</createDateTime><mode>PROD</mode></index>'
            f'{payload}</w:getNsiRequest></s:Body></s:Envelope>').encode()
    request = Request(p.ENDPOINT, data=body, headers={"Content-Type": "text/xml; charset=utf-8"})
    with limiter.open(request, "soap") as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise p.SafeError("EIS NSI response exceeds size limit")
    return decode_nsi_response(raw, request_id)


def parse_public_priz_types(raw):
    root = p.parse(raw)
    result = {}
    for node in root.iter():
        if p.name(node) not in (NSI_TYPES_CODE, "item"):
            continue
        fields = {p.name(child): (child.text or "").strip() for child in node}
        subsystem = fields.get("subsystemType", fields.get("subsystem", ""))
        actual = fields.get("isActual", fields.get("actual", "")).lower()
        public = fields.get("isDistributedPublicly", fields.get("distributedPublicly", "")).lower()
        if (subsystem != "PRIZ" or actual not in ("true", "1") or
                public not in ("true", "1")):
            continue
        code = fields.get("documentType", "")
        title = fields.get("documentName", "")
        if not re.fullmatch(r"[A-Za-z0-9_]+", code) or not title:
            raise p.SafeError("invalid public PRIZ NSI entry")
        if code in result and result[code] != title:
            raise p.SafeError("conflicting public PRIZ NSI entries")
        result[code] = title
    return result


def prepare(state, start=None):
    state.mkdir(parents=True, exist_ok=True)
    config_path = state / "config.json"
    catalog_path = state / "catalog.json"
    if config_path.exists() and catalog_path.exists():
        config = json.loads(config_path.read_text())
        validate(config)
        return config, json.loads(catalog_path.read_text())
    with open(state / "lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = connect(state / "coverage.sqlite")
        init(db)
        limiter = Limiter(REQUESTS_PER_MINUTE, REQUESTS_PER_HOUR, db)
        p.paced_open = limiter.open
        regions = discover_regions(limiter)
        types = discover_types(limiter)
        now = dt.datetime.now(UTC)
        start_day = dt.date.fromisoformat(start) if start else (now - dt.timedelta(hours=3)).date() - dt.timedelta(days=14)
        catalog = {
            "fetched_at": now.isoformat(timespec="seconds"),
            "region_source": REGION_DIRECTORY_URL,
            "nsi_code": NSI_TYPES_CODE,
            "nsi_kind": "all",
            "regions": regions,
            "types": types,
        }
        config = {
            "start": str(start_day),
            "regions": [region["code"] for region in regions],
            "types": [item["code"] for item in types],
            "minute": REQUESTS_PER_MINUTE,
            "hour": REQUESTS_PER_HOUR,
            "workers": WORKERS,
        }
        validate(config)
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, sort_keys=True))
        config_path.write_text(json.dumps(config, sort_keys=True))
        os.chmod(catalog_path, 0o600)
        os.chmod(config_path, 0o600)
        return config, catalog

class Limiter:
    def __init__(self, minute, hour, db):
        self.minute, self.hour = minute, hour
        self.db = db
        self.lock = threading.Lock()
        self.events = collections.deque(row[0] for row in db.execute(
            "SELECT ts FROM requests WHERE ts>? ORDER BY ts", (time.time()-3600,)))
        self.last = 0
        self.pause = 0
        stop = db.execute("SELECT value FROM meta WHERE key='stop_reason'").fetchone()
        self.stop_reason = stop[0] if stop else None
        self.stopped = self.stop_reason is not None

    def acquire(self, kind):
        while True:
            with self.lock:
                if self.stopped:
                    raise p.SafeError("collector stopped")
                now = time.time()
                while self.events and self.events[0] <= now-3600:
                    self.events.popleft()
                recent = [t for t in self.events if t > now-60]
                due = max(self.pause, self.last + 3600/self.hour)
                if len(recent) >= self.minute:
                    due = max(due, recent[-self.minute]+60)
                if len(self.events) >= self.hour:
                    due = max(due, self.events[-self.hour]+3600)
                if due <= now:
                    self.db.execute("INSERT INTO requests VALUES (?,?)", (now,kind))
                    self.db.commit()
                    self.events.append(now)
                    self.last = now
                    return
            time.sleep(min(1,max(.02,due-now)))

    def open(self, req, kind):
        self.acquire(kind)
        try:
            # An opener per request avoids shared mutable urllib state.
            return p.build_opener(p.NoRedirect()).open(req, timeout=120)
        except HTTPError as e:
            raise p.SafeError("HTTP "+str(e.code)) from None

    def backoff(self, seconds, stop=False):
        with self.lock:
            self.pause = max(self.pause,time.time()+seconds)
            self.stopped |= stop

def connect(path):
    db=sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=60000")
    return db

def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS cells(day TEXT,hour TEXT,region TEXT,target TEXT,
      status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
      retry REAL DEFAULT 0, error TEXT, elapsed REAL DEFAULT 0,
      PRIMARY KEY(day,hour,region,target));
    CREATE TABLE IF NOT EXISTS notices(number TEXT,digest TEXT,PRIMARY KEY(number,digest));
    CREATE TABLE IF NOT EXISTS requests(ts REAL,kind TEXT);
    CREATE TABLE IF NOT EXISTS archive_stats(key TEXT PRIMARY KEY,value INTEGER);
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
    """)
    db.commit()

def recover_interrupted_cells(db):
    with db:
        db.execute("UPDATE cells SET status='retry',attempts=attempts+1,error='interrupted',retry=0 "
                   "WHERE status='in_progress'")

def persist_notices(db, records):
    if records:
        with db:
            db.executemany("INSERT OR IGNORE INTO notices VALUES (?,?)", records)

def persist_fetch_progress(fetch, db, lock):
    def wrapped(url,request_id,target,records):
        before=set(records)
        try:
            return fetch(url,request_id,target,records)
        finally:
            with lock:
                persist_notices(db,records-before)
    return wrapped

def plan(db, config, now):
    start=dt.date.fromisoformat(config["start"])
    # UTC, completed calendar days only; keep yesterday for late publications.
    last=(now-dt.timedelta(hours=3)).date()-dt.timedelta(days=1)
    rows=[]
    for offset in range((last-start).days+1):
        day=start+dt.timedelta(days=offset)
        for region in config["regions"]:
            for target in config["types"]:
                rows.append((str(day),"day",region,target))
    # Hourly queries must lag by strictly more than two hours.
    cutoff=(now-dt.timedelta(hours=3)).replace(minute=0,second=0,microsecond=0)
    for hour in range(24):
        instant=dt.datetime.combine(cutoff.date(),dt.time(hour),UTC)
        if instant<=cutoff:
            for region in config["regions"]:
                for target in config["types"]:
                    rows.append((str(instant.date()),str(hour),region,target))
    db.executemany("INSERT OR IGNORE INTO cells(day,hour,region,target) VALUES (?,?,?,?)",rows)
    db.commit()

def summary(db):
    now=time.time()
    states=dict(db.execute("SELECT status,count(*) FROM cells GROUP BY status"))
    total=sum(states.values())
    first=db.execute("SELECT value FROM meta WHERE key='started'").fetchone()
    config_row=db.execute("SELECT value FROM meta WHERE key='config'").fetchone()
    config=json.loads(config_row[0]) if config_row else {}
    stop=db.execute("SELECT value FROM meta WHERE key='stop_reason'").fetchone()
    archives=dict(db.execute("SELECT key,value FROM archive_stats"))
    completed=states.get("done",0)+states.get("split",0)
    return dict(phase="coverage",collector_status="blocked" if stop else "running",
        blocked_reason=stop[0] if stop else None,regions=len(config.get("regions",[])),
        types=len(config.get("types",[])),states=states,total=total,
        completed=completed, percent=round(100*completed/max(total,1),2),
        unique_tenders=db.execute("SELECT count(DISTINCT number) FROM notices").fetchone()[0],
        unique_notices=db.execute("SELECT count(*) FROM notices").fetchone()[0],
        archives=archives.get("archives",0),archive_bytes=archives.get("bytes",0),
        xml_files=archives.get("xml",0),archive_notice_occurrences=archives.get("notices",0),
        requests=dict(db.execute("SELECT kind,count(*) FROM requests GROUP BY kind")),
        requests_last_minute=db.execute("SELECT count(*) FROM requests WHERE ts>?",(now-60,)).fetchone()[0],
        requests_last_hour=db.execute("SELECT count(*) FROM requests WHERE ts>?",(now-3600,)).fetchone()[0],
        elapsed_seconds=round(now-float(first[0]),1) if first else 0,
        initial_daily=dict(db.execute("SELECT status,count(*) FROM cells WHERE hour='day' AND day < date((SELECT value FROM meta WHERE key='started'),'unixepoch') GROUP BY status")),
        errors=dict(db.execute("SELECT error,count(*) FROM cells WHERE status='retry' GROUP BY error")),
        worker_seconds=round(db.execute("SELECT coalesce(sum(elapsed),0) FROM cells").fetchone()[0],1))

def process(key, limiter):
    day,hour,region,target=key
    began=time.monotonic()
    try:
        records=p.cell(region,day,hour,"44","PRIZ",target)
        return records,None,time.monotonic()-began
    except Exception as e:
        reason=str(e) if isinstance(e,p.SafeError) else type(e).__name__
        # Never log arbitrary exception text; SafeError is controlled by the probe.
        if reason in ("EIS code 24","EIS code 34","EIS code 35","EIS code 38","HTTP 401","HTTP 403"):
            limiter.backoff(0,stop=True)
        elif reason in ("EIS code 13","HTTP 429"):
            limiter.backoff(3600)
        elif reason in ("EIS code 27","EIS code 28","EIS code 30","EIS code 31"):
            limiter.backoff(0)
        else:
            limiter.backoff(2)
        return None,reason,time.monotonic()-began

def record_archive_stats(db, fields):
    with db:
        for key in ("bytes","xml","other_files","notices"):
            value=int(fields.get(key,0))
            if value:
                db.execute("INSERT INTO archive_stats(key,value) VALUES (?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",(key,value))
        db.execute("INSERT INTO archive_stats(key,value) VALUES ('archives',1) "
                   "ON CONFLICT(key) DO UPDATE SET value=value+1")


def finish(db,key,result,now=None):
    records,error,elapsed=result
    now=time.time() if now is None else now
    with db:
        if error is None:
            db.executemany("INSERT OR IGNORE INTO notices VALUES (?,?)",records)
            db.execute("UPDATE cells SET status='done',attempts=attempts+1,error=NULL,elapsed=elapsed+? WHERE day=? AND hour=? AND region=? AND target=?",(elapsed,*key))
        elif key[1]=="day" and error in ("EIS code 32","EIS code 33"):
            db.execute("UPDATE cells SET status='split',attempts=attempts+1,error=?,elapsed=elapsed+? WHERE day=? AND hour=? AND region=? AND target=?",
                       (error,elapsed,*key))
            db.executemany("INSERT OR IGNORE INTO cells(day,hour,region,target) VALUES (?,?,?,?)",
                           [(key[0],str(hour),key[2],key[3]) for hour in range(24)])
        elif error in ("EIS code 24","EIS code 34","EIS code 35","EIS code 38","HTTP 401","HTTP 403"):
            db.execute("UPDATE cells SET status='blocked',attempts=attempts+1,error=?,elapsed=elapsed+? WHERE day=? AND hour=? AND region=? AND target=?",
                       (error,elapsed,*key))
            db.execute("INSERT OR IGNORE INTO meta VALUES ('stop_reason',?)",(error,))
        elif error in ("EIS code 27","EIS code 28","EIS code 30","EIS code 31"):
            db.execute("UPDATE cells SET status='blocked',attempts=attempts+1,error=?,elapsed=elapsed+? WHERE day=? AND hour=? AND region=? AND target=?",
                       (error,elapsed,*key))
        else:
            attempts=db.execute("SELECT attempts FROM cells WHERE day=? AND hour=? AND region=? AND target=?",key).fetchone()[0]
            db.execute("UPDATE cells SET status='retry',attempts=attempts+1,error=?,retry=?,elapsed=elapsed+? WHERE day=? AND hour=? AND region=? AND target=?",
                       (error,now+min(3600,60*2**min(attempts,6)),elapsed,*key))

def validate(config):
    if not config["regions"] or not config["types"]:
        raise ValueError("empty scope")
    if any(not re.fullmatch(r"[0-9]{2}",r) for r in config["regions"]):
        raise ValueError("invalid region")
    if any(not re.fullmatch(r"[A-Za-z0-9_]+",t) for t in config["types"]):
        raise ValueError("invalid type")
    if not 1<=config["minute"]<=90 or not 1<=config["hour"]<=4000:
        raise ValueError("invalid quota")
    if not 1<=config["workers"]<=64:
        raise ValueError("invalid resource bound")
    dt.date.fromisoformat(config["start"])

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("mode",choices=["prepare","run","status"])
    ap.add_argument("--state",required=True,type=Path)
    ap.add_argument("--config",type=Path)
    ap.add_argument("--start")
    args=ap.parse_args()
    os.umask(0o077)
    if args.mode=="status":
        db=sqlite3.connect("file:"+str(args.state/"coverage.sqlite")+"?mode=ro",uri=True)
        print(json.dumps(summary(db),ensure_ascii=False))
        return
    if os.environ.get("EIS_TEST_COLLECTOR")!="1" or not p.TOKEN:
        raise RuntimeError("explicit TEST flag and token required")
    if args.mode=="prepare":
        config,catalog=prepare(args.state,args.start)
        db=sqlite3.connect(args.state/"coverage.sqlite")
        print(json.dumps({"phase":"prepared","regions":len(catalog["regions"]),
                          "types":len(catalog["types"]),"start":config["start"],
                          "requests":summary(db)["requests"]},ensure_ascii=False))
        return
    if args.config is None:
        args.config=args.state/"config.json"
    config=json.loads(args.config.read_text())
    validate(config)
    args.state.mkdir(parents=True,exist_ok=True)
    with open(args.state/"lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db=connect(args.state/"coverage.sqlite")
        init(db)
        frozen=json.dumps(config,sort_keys=True)
        old=db.execute("SELECT value FROM meta WHERE key='config'").fetchone()
        if old and old[0]!=frozen:
            raise RuntimeError("configuration changed; use explicit new state directory")
        with db:
            db.execute("INSERT OR IGNORE INTO meta VALUES ('config',?)",(frozen,))
            db.execute("INSERT OR IGNORE INTO meta VALUES ('started',?)",(str(time.time()),))
        recover_interrupted_cells(db)
        quota=sqlite3.connect(args.state/"coverage.sqlite",timeout=60,check_same_thread=False)
        quota.execute("PRAGMA busy_timeout=60000")
        limiter=Limiter(config["minute"],config["hour"],quota)
        p.paced_open=limiter.open
        # Keep only aggregate progress in stdout; detailed errors are persisted.
        def capture_archive(**fields):
            if fields.get("phase")=="archive":
                with limiter.lock:
                    record_archive_stats(quota,fields)
        p.emit=capture_archive
        original_call=p.call
        local=threading.local()
        def bounded_call(method,payload,original_uid=None):
            if method=="getDocsByOrgRegion": local.started=time.monotonic()
            elif time.monotonic()-local.started>900: raise p.SafeError("preparation timeout")
            return original_call(method,payload,original_uid)
        p.call=bounded_call
        p.fetch=persist_fetch_progress(p.fetch,quota,limiter.lock)
        last_plan=last_report=0
        pending={}
        print(json.dumps(summary(db),ensure_ascii=False),flush=True)
        with cf.ThreadPoolExecutor(max_workers=config["workers"]) as pool:
            while not limiter.stopped:
                now=time.time()
                if now-last_plan>=60:
                    plan(db,config,dt.datetime.now(UTC))
                    last_plan=now
                if now-last_report>=60:
                    print(json.dumps(summary(db),ensure_ascii=False),flush=True)
                    last_report=now
                room=config["workers"]-len(pending)
                if room:
                    rows=db.execute("SELECT day,hour,region,target FROM cells WHERE status IN ('pending','retry') AND retry<=? ORDER BY CASE WHEN hour='day' THEN 0 ELSE 1 END, day DESC,attempts,region,target LIMIT ?",(now,room)).fetchall()
                    with db:
                        for row in rows:
                            db.execute("UPDATE cells SET status='in_progress' WHERE day=? AND hour=? AND region=? AND target=?",row)
                            pending[pool.submit(process,row,limiter)]=row
                if not pending:
                    time.sleep(5)
                    continue
                done,_=cf.wait(pending,timeout=1,return_when=cf.FIRST_COMPLETED)
                for future in done:
                    finish(db,pending.pop(future),future.result())
            for future,key in pending.items():
                finish(db,key,future.result())
        print(json.dumps(summary(db),ensure_ascii=False),flush=True)
        while limiter.stopped:
            time.sleep(60)
            print(json.dumps(summary(db),ensure_ascii=False),flush=True)

if __name__=="__main__":
    main()
