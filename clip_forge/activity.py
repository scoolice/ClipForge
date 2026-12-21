"""Tracks what Clip Forge is doing right now, for the dashboard's Running/Idle
indicator. app._exclusive() calls begin()/end() around every job (scheduled or
from a dashboard button); the pipeline stages call step() as they work through
clips so the dashboard can say e.g. "analyzing clip 3 of 19".
"""
import threading
import time

# Jobs run on background threads while Flask reads snapshot() from request
# threads, so every read and write of _job happens while holding this lock.
_lock = threading.Lock()
_job = None  # {"label", "step", "started"} while a job is running


def begin(label):
    """Marks a job as started; label is the name shown on the dashboard."""
    global _job
    with _lock:
        _job = {"label": label, "step": None, "started": time.time()}


def step(text):
    """Updates the progress text for the running job (ignored when idle)."""
    with _lock:
        if _job is not None:
            _job["step"] = text


def end():
    """Marks the running job as finished, so the dashboard shows Idle."""
    global _job
    with _lock:
        _job = None


def snapshot():
    """The current job as a plain dict, or None when idle."""
    with _lock:
        return dict(_job) if _job else None
