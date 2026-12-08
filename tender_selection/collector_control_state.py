"""Fixed, non-executable file protocol between web and host."""
import json
import os
from pathlib import Path
import tempfile
import time

STATES = {"run", "pause"}
ACTUAL = {"running", "stopped", "starting", "stopping", "blocked", "error"}


def atomic_write(directory, name, content):
    directory = Path(directory)
    fd, temporary = tempfile.mkstemp(prefix=".control-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o644)
        os.replace(temporary, directory / name)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def desired(directory):
    value = (Path(directory) / "desired").read_text(encoding="utf-8").strip()
    if value not in STATES:
        raise ValueError("Invalid collector request")
    return value


def set_desired(directory, value):
    if value not in STATES:
        raise ValueError("Invalid collector request")
    atomic_write(directory, "desired", value + "\n")


def publish(directory, actual, detail=""):
    if actual not in ACTUAL:
        raise ValueError("Invalid collector status")
    atomic_write(directory, "status.json", json.dumps(
        {"actual": actual, "detail": detail, "at": time.time()}, ensure_ascii=False))


def snapshot(directory):
    wanted = None
    try:
        wanted = desired(directory)
        result = json.loads((Path(directory) / "status.json").read_text(encoding="utf-8"))
        if result["actual"] not in ACTUAL or not 0 <= time.time() - result["at"] <= 180:
            raise ValueError("Stale or invalid collector status")
        return {"available": True, "enabled": wanted == "run",
                "actual": result["actual"], "detail": str(result.get("detail", ""))[:200]}
    except (OSError, ValueError, TypeError, KeyError):
        return {"available": False, "enabled": wanted == "run",
                "actual": "unknown", "detail": "Нет подтверждения от сервера"}
