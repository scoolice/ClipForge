"""Tracks what Clip Forge is doing right now, for the dashboard's Running/Idle
indicator. app._exclusive() calls begin()/end() around every job (scheduled or
from a dashboard button); the pipeline stages call step() as they work through
clips so the dashboard can say e.g. "analyzing clip 3 of 19".
"""
import threading
import time

_lock = threading.Lock()
_job = None  # {"label", "step", "started"} while a job is running


def begin(label):
    global _job
    with _lock:
        _job = {"label": label, "step": None, "started": time.time()}


def step(text):
    with _lock:
        if _job is not None:
            _job["step"] = text


def end():
    global _job
    with _lock:
        _job = None


def snapshot():
    """The current job as a plain dict, or None when idle."""
    with _lock:
        return dict(_job) if _job else None
