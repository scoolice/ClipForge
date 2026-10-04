import logging
import os
import queue
import threading
from logging.handlers import RotatingFileHandler

_configured = False
_subscribers = []
_subscribers_lock = threading.Lock()


class BroadcastHandler(logging.Handler):
    """Pushes every formatted log line to all currently-subscribed queues,
    so the dashboard can stream new lines to the browser the instant they
    happen (see subscribe/unsubscribe below and app.py's /api/stream route).
    """

    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:  # noqa: BLE001
            return
        with _subscribers_lock:
            subs = list(_subscribers)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass  # a slow/disconnected client shouldn't block logging


def subscribe():
    q = queue.Queue(maxsize=1000)
    with _subscribers_lock:
        _subscribers.append(q)
    return q


def unsubscribe(q):
    with _subscribers_lock:
        if q in _subscribers:
            _subscribers.remove(q)


def get_logger(cfg, name="clip_forge"):
    global _configured
    logger = logging.getLogger(name)
    if not _configured:
        log_path = os.path.join(cfg["paths"]["logs"], "clip_forge.log")
        fmt = logging.Formatter("%(asctime)s | %(name)s | %(levelname)s | %(message)s",
                                 datefmt="%Y-%m-%d %H:%M:%S")
        fh = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        bh = BroadcastHandler()
        bh.setFormatter(fmt)
        root = logging.getLogger("clip_forge")
        root.setLevel(logging.INFO)
        root.addHandler(fh)
        root.addHandler(sh)
        root.addHandler(bh)
        _configured = True
    return logging.getLogger(name)


def tail_log(cfg, n=200):
    log_path = os.path.join(cfg["paths"]["logs"], "clip_forge.log")
    if not os.path.exists(log_path):
        return []
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    return [l.rstrip("\n") for l in lines[-n:]]
