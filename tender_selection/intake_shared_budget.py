"""One host-wide rolling EIS budget for TEST and PROD.

The existing PostgreSQL receipts still support source-local diagnostics and
priority. Only the common reservation authorizes an actual network attempt.
The common volume contains timestamps, never tokens or business records.
"""
from contextlib import contextmanager,closing
from datetime import datetime
from pathlib import Path
import os
import sqlite3
import time

from .intake_quota import SafeError


def path():
    root=os.getenv("PSADMIN_SHARED_INTAKE_QUOTA_DIR")
    return Path(root)/"eis-budget-v1.sqlite3" if root else None


@contextmanager
def ledger(*, initialize=False):
    target=path()
    if target is None or (not initialize and not target.is_file()):
        raise SafeError("Общий лимит ЕИС ещё не подключён")
    db=sqlite3.connect(target,timeout=5,isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        if initialize:
            db.execute("CREATE TABLE IF NOT EXISTS receipts (at REAL NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS receipt_time ON receipts(at)")
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), ready INTEGER NOT NULL, hold_until REAL NOT NULL, spacing REAL NOT NULL, next_at REAL NOT NULL, rejected_at REAL NOT NULL, baseline REAL NOT NULL)")
            db.execute("INSERT OR IGNORE INTO state VALUES (1,0,0,0,0,0,0)")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def ready():
    target=path()
    if target is None or not target.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"{target.as_uri()}?mode=ro",uri=True,timeout=1)) as db:
            return bool(db.execute("SELECT ready FROM state WHERE id=1").fetchone()[0])
    except (OSError,sqlite3.Error,TypeError,IndexError):
        return False


def activate():
    # Run once on PROD only after every consumer uses the shared gate.
    # No external requests; import the still-relevant pre-switch receipts.
    from django.utils import timezone
    from datetime import timedelta
    from .models import EisRequestReceipt,EisIntakeSettings
    from .scheduler import background_collection_enabled
    if not background_collection_enabled() or path() is None:
        raise SafeError("Activate the shared ledger on PROD only")
    now=timezone.now()
    recent=EisRequestReceipt.objects.filter(source="eis",at__gt=now-timedelta(hours=1))
    attempts=list(recent.exclude(kind="quota_block").values_list("at",flat=True))
    blocks=list(recent.filter(kind="quota_block",at__gt=now).values_list("at",flat=True))
    recovery=EisIntakeSettings.load().controller.get("quota_recovery",{}).get("eis",{})
    with ledger(initialize=True) as db:
        if db.execute("SELECT ready FROM state WHERE id=1").fetchone()[0]:
            return
        # Conservative when a request straddles the cutover: counting twice
        # may defer work, never exceed the documented rolling quota.
        db.executemany("INSERT INTO receipts VALUES (?)",[(x.timestamp(),) for x in attempts])
        hold=max([0]+[x.timestamp() for x in blocks])
        next_at=datetime.fromisoformat(recovery["next_at"]).timestamp() if recovery.get("next_at") else 0
        rejected=datetime.fromisoformat(recovery["rejected_at"]).timestamp() if recovery.get("rejected_at") else 0
        db.execute("UPDATE state SET ready=1,hold_until=max(hold_until,?),spacing=max(spacing,?),next_at=max(next_at,?),rejected_at=max(rejected_at,?),baseline=max(baseline,?) WHERE id=1",
                   (hold,float(recovery.get("interval",0)),next_at,rejected,float(recovery.get("baseline",0))))


def reserve(limits,timeout=None):
    if path() is None:
        return
    started=time.monotonic()
    max_window=max(seconds for seconds,_ in limits)
    while True:
        # PROD can initialize accounting before the explicit activation;
        # TEST cannot make provider calls until activation is verified.
        required=os.getenv("PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED")=="1"
        with ledger(initialize=not required and not path().is_file()) as db:
            now=time.time()
            active,hold,spacing,next_at,_,_=db.execute("SELECT ready,hold_until,spacing,next_at,rejected_at,baseline FROM state WHERE id=1").fetchone()
            if required and not active:
                raise SafeError("Общий лимит ЕИС ещё не подключён")
            db.execute("DELETE FROM receipts WHERE at<=?",(now-max_window,))
            due=max(now,hold,next_at)
            for seconds,limit in limits:
                row=db.execute("SELECT at FROM receipts WHERE at>? ORDER BY at DESC LIMIT 1 OFFSET ?",(now-seconds,limit-1)).fetchone()
                if row:
                    due=max(due,row[0]+seconds)
            delay=due-now
            if delay<=0:
                db.execute("INSERT INTO receipts VALUES (?)",(now,))
                if spacing:
                    db.execute("UPDATE state SET next_at=? WHERE id=1",(now+spacing,))
                return
        if timeout is not None and time.monotonic()-started+delay>=timeout:
            raise SafeError("quota busy; request deferred")
        time.sleep(min(delay,10))


def blocked(delay,*,recovery=None):
    if path() is None:
        return
    with ledger() as db:
        now=time.time()
        if recovery:
            db.execute("UPDATE state SET spacing=max(spacing,?),baseline=max(baseline,?),next_at=max(next_at,?),rejected_at=? WHERE id=1",
                       (recovery["interval"],recovery["baseline"],now+delay,now))
        else:
            db.execute("UPDATE state SET hold_until=max(hold_until,?) WHERE id=1",(now+delay,))


def accepted(at):
    if path() is None or at is None:
        return
    with ledger() as db:
        spacing,rejected,baseline=db.execute("SELECT spacing,rejected_at,baseline FROM state WHERE id=1").fetchone()
        if spacing and at.timestamp()>=rejected:
            spacing=spacing/2 if spacing/2>baseline else 0
            db.execute("UPDATE state SET spacing=? WHERE id=1",(spacing,))
