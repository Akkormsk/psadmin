"""Standalone TEST-only EIS coverage collector; no application DB or AI."""
import argparse
import collections
import concurrent.futures as cf
import datetime as dt
import fcntl
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
import probe_eis_manifest as p

UTC = dt.timezone.utc

class Limiter:
    def __init__(self, minute, hour, db):
        self.minute, self.hour = minute, hour
        self.db = db
        self.lock = threading.Lock()
        self.events = collections.deque(row[0] for row in db.execute(
            "SELECT ts FROM requests WHERE ts>? ORDER BY ts", (time.time()-3600,)))
        self.last = 0
        self.pause = 0
        self.stopped = False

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
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
    """)
    db.commit()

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
    states=dict(db.execute("SELECT status,count(*) FROM cells GROUP BY status"))
    total=sum(states.values())
    first=db.execute("SELECT value FROM meta WHERE key='started'").fetchone()
    return dict(phase="coverage",states=states,total=total,
        completed=states.get("done",0), percent=round(100*states.get("done",0)/max(total,1),2),
        unique_tenders=db.execute("SELECT count(DISTINCT number) FROM notices").fetchone()[0],
        unique_notices=db.execute("SELECT count(*) FROM notices").fetchone()[0],
        requests=dict(db.execute("SELECT kind,count(*) FROM requests GROUP BY kind")),
        elapsed_seconds=round(time.time()-float(first[0]),1) if first else 0,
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
        if reason in ("EIS code 5","EIS code 35","HTTP 401","HTTP 403"):
            limiter.backoff(0,stop=True)
        elif reason in ("EIS code 13","EIS code 34","HTTP 429"):
            limiter.backoff(600)
        else:
            limiter.backoff(2)
        return None,reason,time.monotonic()-began

def finish(db,key,result,now=None):
    records,error,elapsed=result
    now=time.time() if now is None else now
    with db:
        if error is None:
            db.executemany("INSERT OR IGNORE INTO notices VALUES (?,?)",records)
            db.execute("UPDATE cells SET status='done',attempts=attempts+1,error=NULL,elapsed=elapsed+? WHERE day=? AND hour=? AND region=? AND target=?",(elapsed,*key))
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
    ap.add_argument("mode",choices=["run","status"])
    ap.add_argument("--state",required=True,type=Path)
    ap.add_argument("--config",type=Path)
    args=ap.parse_args()
    os.umask(0o077)
    if args.mode=="status":
        db=sqlite3.connect("file:"+str(args.state/"coverage.sqlite")+"?mode=ro",uri=True)
        print(json.dumps(summary(db),ensure_ascii=False))
        return
    if os.environ.get("EIS_TEST_COLLECTOR")!="1" or not p.TOKEN:
        raise RuntimeError("explicit TEST flag and token required")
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
        quota=sqlite3.connect(args.state/"coverage.sqlite",timeout=60,check_same_thread=False)
        quota.execute("PRAGMA busy_timeout=60000")
        limiter=Limiter(config["minute"],config["hour"],quota)
        p.paced_open=limiter.open
        # Keep only aggregate progress in stdout; detailed errors are persisted.
        p.emit=lambda **fields: None
        original_call=p.call
        local=threading.local()
        def bounded_call(method,payload,original_uid=None):
            if method=="getDocsByOrgRegion": local.started=time.monotonic()
            elif time.monotonic()-local.started>900: raise p.SafeError("preparation timeout")
            return original_call(method,payload,original_uid)
        p.call=bounded_call
        last_plan=last_report=0
        pending={}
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
                    rows=db.execute("SELECT day,hour,region,target FROM cells WHERE status IN ('pending','retry') AND retry<=? ORDER BY CASE WHEN hour='day' THEN 0 ELSE 1 END, day DESC,attempts,region,target",(now,))
                    active=set(pending.values())
                    for row in rows:
                        if row in active: continue
                        pending[pool.submit(process,row,limiter)]=row
                        active.add(row)
                        room-=1
                        if not room: break
                if not pending:
                    time.sleep(5)
                    continue
                done,_=cf.wait(pending,timeout=1,return_when=cf.FIRST_COMPLETED)
                for future in done:
                    finish(db,pending.pop(future),future.result())
            for future,key in pending.items():
                finish(db,key,future.result())
        print(json.dumps(summary(db),ensure_ascii=False),flush=True)
        raise SystemExit(1)

if __name__=="__main__":
    main()
