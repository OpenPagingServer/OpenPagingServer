import shutil
import sqlite3
import time
from pathlib import Path
from threading import Lock

import psutil

from active_broadcast_store import broadcast_widget_visibility


SYSTEM_STATUS_INTERVAL = 5
_SERVER_ROOT = Path(__file__).resolve().parent.parent
_sample_lock = Lock()
_sample = None
_sampled_at = -float("inf")


def _read_metrics():
    cpu = psutil.cpu_percent(interval=0.2)
    memory = psutil.virtual_memory()
    storage = shutil.disk_usage(_SERVER_ROOT)
    uptime = max(0, int(time.time() - psutil.boot_time()))
    try:
        active_broadcasts = len(broadcast_widget_visibility(0))
    except (OSError, sqlite3.Error):
        active_broadcasts = None
    return {
        "cpu": cpu,
        "memory": {"percent": memory.percent, "used": memory.total - memory.available, "total": memory.total},
        "storage": {"percent": round(100 * storage.used / storage.total, 1) if storage.total else 0,
                    "used": storage.used, "total": storage.total},
        "uptime": uptime,
        "active_broadcasts": active_broadcasts,
    }


def latest_system_status():
    global _sample, _sampled_at
    with _sample_lock:
        if time.monotonic() - _sampled_at >= SYSTEM_STATUS_INTERVAL:
            try:
                _sample = _read_metrics()
            except (OSError, psutil.Error):
                _sample = None
            _sampled_at = time.monotonic()
        return _sample
