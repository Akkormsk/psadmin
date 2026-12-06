"""On-demand TEST entry point for the existing intake controller."""
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
from datetime import datetime,timedelta
from pathlib import Path

from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from .models import EisIntakeSettings
from .scheduler import background_collection_enabled

LOCK=Path("/tmp/psadmin-manual-intake.lock")


def manual_environment():
    return os.getenv("PSADMIN_MANUAL_SYNC_UI")=="1" and not background_collection_enabled()


def signature(cfg):
    return hashlib.sha256(json.dumps([cfg.scope,cfg.rules],sort_keys=True).encode()).hexdigest()


def locked_file():
    stream=LOCK.open("a+")
    try:
        fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        stream.close()
        return None
    return stream


def running():
    if not manual_environment():
        return False
    stream=locked_file()
    if stream is None:
        return True
    stream.close()
    return False


def start():
    from .eis_intake_rules import source_network_enabled
    from .intake_shared_budget import ready
    if not manual_environment() or not source_network_enabled() or not ready():
        raise ValueError("Ручной сбор недоступен: общий лимит источников ещё не подключён.")
    cfg=EisIntakeSettings.load()
    if not cfg.controller.get("activation_verified"):
        raise ValueError("Доступ к источникам не подтверждён.")
    stream=locked_file()
    if stream is None:
        return False
    try:
        now=timezone.now()
        args=[sys.executable,"manage.py","collect_eis","--manual-at",now.isoformat(),
              "--manual-signature",signature(cfg),"--manual-lock-fd",str(stream.fileno())]
        process=subprocess.Popen(args,cwd=Path(__file__).resolve().parents[1],
                                 pass_fds=(stream.fileno(),),start_new_session=True,
                                 stdin=subprocess.DEVNULL)
        threading.Thread(target=process.wait,daemon=True).start()
        return True
    finally:
        stream.close()


def set_status(**values):
    with transaction.atomic():
        cfg=EisIntakeSettings.objects.select_for_update().get(pk=1)
        cfg.controller={**cfg.controller,"manual_run":{**cfg.controller.get("manual_run",{}),**values}}
        cfg.save(update_fields=["controller"])


def execute(at,expected_signature,lock_fd):
    from .eis_intake_rules import source_network_enabled
    from .intake_controller import run
    from .intake_registry import adapters,selected
    from .intake_shared_budget import ready
    if not manual_environment() or not source_network_enabled() or not ready():
        raise CommandError("Ручной сбор доступен только на TEST с общим лимитом.")
    if lock_fd is None:
        raise CommandError("Запустите разовый обход кнопкой.")
    os.fstat(lock_fd)
    # The web process passes the held lock; child owns it for its lifetime.
    at=datetime.fromisoformat(at)
    if timezone.is_naive(at) or at>timezone.now():
        raise CommandError("Некорректная граница обхода.")
    cfg=EisIntakeSettings.load()
    if signature(cfg)!=expected_signature or not cfg.controller.get("activation_verified"):
        set_status(state="partial",reason="Настройки изменились или доступ не подтверждён.",finished_at=timezone.now().isoformat())
        raise CommandError("Настройки изменились или доступ не подтверждён.")
    if not any(selected(cfg.scope,a.key) and a.authorized(cfg.controller) and not cfg.controller.get("source_faults",{}).get(a.key) for a in adapters()):
        raise CommandError("Нет разрешённых источников.")
    previous=cfg.controller.get("manual_run",{}).get("previous_enabled",False) if cfg.controller.get("manual_run",{}).get("state")=="running" else cfg.enabled
    # Safety ceiling for the lifetime of a single process, not an API rate.
    deadline=at+timedelta(seconds=int(os.getenv("PSADMIN_MANUAL_MAX_SECONDS","21600")))
    os.environ["PSADMIN_MANUAL_DEADLINE"]=str(deadline.timestamp())
    set_status(state="running",started_at=at.isoformat(),finished_at=None,reason="",done=0,incomplete=0,previous_enabled=previous)
    EisIntakeSettings.objects.filter(pk=1).update(enabled=True)
    try:
        result=run(watch=False,manual_at=at,manual_deadline=deadline)
        set_status(state="partial" if result["incomplete"] or result["reason"] else "done",**result)
    except Exception as exc:
        set_status(state="partial",reason=type(exc).__name__)
        raise
    finally:
        EisIntakeSettings.objects.filter(pk=1).update(enabled=previous)
        set_status(finished_at=timezone.now().isoformat())
        os.environ.pop("PSADMIN_MANUAL_DEADLINE",None)
        os.close(lock_fd)
