"""Host-only reconciliation; no Docker socket or shell commands in web."""
import fcntl
import json
import re
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tender_selection.collector_control_state import desired, publish

COLLECTOR = "psadmin-source-collector-1"
WEB = "psadmin-web-1"
# Measured collector ~240 MiB; allow 384 MiB and retain 256 MiB host reserve.
START_HEADROOM_MIB = 384 + 256


def docker(*args, timeout=15):
    return subprocess.run(["docker", *args], check=True, text=True,
                          capture_output=True, timeout=timeout).stdout.strip()


def inspect(name, service):
    row = json.loads(docker("inspect", name))[0]
    labels = row["Config"]["Labels"] or {}
    if (labels.get("com.docker.compose.project") != "psadmin"
            or labels.get("com.docker.compose.service") != service):
        raise RuntimeError("Unexpected container identity")
    return row


def available_mib():
    return int(re.search(r"^MemAvailable:\s+(\d+) kB",
                         Path("/proc/meminfo").read_text(), re.M).group(1)) // 1024


def reconcile(directory):
    wanted = desired(directory)
    worker = inspect(COLLECTOR, "source-collector")
    state = worker["State"]
    if wanted == "pause":
        if state["Running"] or state["Restarting"]:
            publish(directory, "stopping", "Завершение текущих задач")
            docker("stop", "--time", "120", COLLECTOR, timeout=140)
        state = inspect(COLLECTOR, "source-collector")["State"]
        if state["Running"] or state["Restarting"]:
            raise RuntimeError("Collector did not stop")
        detail = "Очередь и фильтры сохранены"
        if state.get("ExitCode") not in (None, 0):
            detail = "Сборщик остановлен; прерванные задачи восстановятся при запуске"
        publish(directory, "stopped", detail)
        return
    web = inspect(WEB, "web")
    if worker["Image"] != web["Image"] or not web["State"]["Running"]:
        publish(directory, "blocked", "Версия сборщика не соответствует работающему приложению")
        return
    if state["Restarting"]:
        publish(directory, "error", "Сборщик перезапускается; проверьте журнал")
        return
    if not state["Running"]:
        if available_mib() < START_HEADROOM_MIB:
            publish(directory, "blocked", "Недостаточно RAM; остановите Hermes или увеличьте память")
            return
        if desired(directory) != "run":
            publish(directory, "stopped")
            return
        publish(directory, "starting", "Запуск сохранённого сборщика")
        docker("start", COLLECTOR, timeout=40)
        time.sleep(3)
        state = inspect(COLLECTOR, "source-collector")["State"]
    if not state["Running"] or state["Restarting"]:
        publish(directory, "error", "Сборщик не удержал запуск; проверьте журнал")
        return
    publish(directory, "running", "Контейнер запущен; ход сбора — в мониторинге")


def main():
    home = Path.home()
    directory = home / "psadmin-collector-control"
    if not directory.is_dir():
        return
    with (home / ".psadmin-production-release.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            reconcile(directory)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            publish(directory, "error", "Не удалось изменить состояние сборщика; проверьте журнал")
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
