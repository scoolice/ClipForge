"""Sets up Clip Forge's logging: every log line goes to a rotating log file,
the console, and any dashboard browser tabs that are watching the live log.
"""
import logging
import os
import queue
import threading
from logging.handlers import RotatingFileHandler

_configured = False  # handlers are attached only once, on the first get_logger()

# One queue per open dashboard log stream. Log lines are written from many
# threads, so the list is guarded by a lock.
_subscribers = []
_subscribers_lock = threading.Lock()


class BroadcastHandler(logging.Handler):
    """Pushes every formatted log line to all currently-subscribed queues,
    so the dashboard can stream new lines to the browser the instant they
    happen (see subscribe/unsubscribe below and app.py's /api/stream route).
    """

    def emit(self, record):
        try:
            formatted_line = self.format(record)
        except Exception:  # noqa: BLE001
            return
        # Copy the list so we don't hold the lock while pushing to every queue.
        with _subscribers_lock:
            subscriber_queues = list(_subscribers)
        for subscriber_queue in subscriber_queues:
            try:
                subscriber_queue.put_nowait(formatted_line)
            except queue.Full:
                pass  # a slow/disconnected client shouldn't block logging


def subscribe():
    """Returns a new queue that will receive every log line from now on.
    The size cap stops a stalled browser tab from using unbounded memory."""
    line_queue = queue.Queue(maxsize=1000)
    with _subscribers_lock:
        _subscribers.append(line_queue)
    return line_queue


def unsubscribe(line_queue):
    """Stops sending log lines to a queue returned by subscribe()."""
    with _subscribers_lock:
        if line_queue in _subscribers:
            _subscribers.remove(line_queue)


def get_logger(cfg, name="clip_forge"):
    """Returns the named logger. The handlers are attached to the parent
    "clip_forge" logger, so every "clip_forge.something" logger shares them."""
    global _configured
    if not _configured:
        log_path = os.path.join(cfg["paths"]["logs"], "clip_forge.log")
        line_format = logging.Formatter("%(asctime)s | %(name)s | %(levelname)s | %(message)s",
                                        datefmt="%Y-%m-%d %H:%M:%S")
        # Start a new file at about 2 MB and keep the 5 most recent old ones.
        file_handler = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=5,
                                           encoding="utf-8")
        file_handler.setFormatter(line_format)
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(line_format)
        dashboard_handler = BroadcastHandler()
        dashboard_handler.setFormatter(line_format)
        parent_logger = logging.getLogger("clip_forge")
        parent_logger.setLevel(logging.INFO)
        parent_logger.addHandler(file_handler)
        parent_logger.addHandler(console_handler)
        parent_logger.addHandler(dashboard_handler)
        _configured = True
    return logging.getLogger(name)


def tail_log(cfg, line_count=200):
    """Returns the last line_count lines of the log file, without newlines."""
    log_path = os.path.join(cfg["paths"]["logs"], "clip_forge.log")
    if not os.path.exists(log_path):
        return []
    with open(log_path, "r", encoding="utf-8", errors="replace") as log_file:
        lines = log_file.readlines()
    return [line.rstrip("\n") for line in lines[-line_count:]]
