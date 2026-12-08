"""Administrator-only infrastructure operation, not an agent tool."""
import os
from pathlib import Path
from .collector_control_state import snapshot, set_desired
from .scheduler import background_collection_enabled


def directory():
    value = os.getenv("PSADMIN_COLLECTOR_CONTROL_DIR")
    if (not value or os.getenv("PSADMIN_MANUAL_SYNC_UI") == "1"
            or not background_collection_enabled()):
        return None
    return Path(value)


def status():
    path = directory()
    if path is None:
        return {"available": False, "enabled": False, "actual": "unmanaged",
                "detail": "Фоновое управление недоступно в этом окружении"}
    return snapshot(path)


def request_state(value):
    path = directory()
    if path is None or not snapshot(path)["available"]:
        raise ValueError("Управление сборщиком недоступно")
    set_desired(path, value)
    return snapshot(path)
