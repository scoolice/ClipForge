"""Simple SQLite wrapper tracking every clip through the pipeline.

Statuses: converting -> converted -> review -> queue -> posted
                                  \\-> rejected (restorable to review)

Failures never get a status of their own. A failed clip stays visible on the
Review tab with error_message set and error_stage saying which step failed
('convert', 'analyze', 'metadata' or 'post'), so it can be fixed from there.
"""
import sqlite3
import json
import uuid
import datetime
import threading

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    original_filename TEXT,
    inbox_path TEXT,
    converted_path TEXT,
    thumbnail_path TEXT,
    duration_seconds REAL,
    status TEXT NOT NULL DEFAULT 'inbox',
    score INTEGER,
    game TEXT,
    flags_json TEXT DEFAULT '{}',
    description TEXT,
    title TEXT,
    caption TEXT,
    hashtags TEXT,
    youtube_tags TEXT,
    reject_reason TEXT,
    error_message TEXT,
    error_stage TEXT,
    created_at TEXT,
    updated_at TEXT,
    posted_at TEXT,
    platforms_json TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_clips_status ON clips(status);
"""


def connect(cfg):
    conn = sqlite3.connect(cfg["paths"]["db"], check_same_thread=False)
    conn.row_factory = sqlite3.Row
    with _lock:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    return conn


def _migrate(conn):
    """Adds columns to an existing database that predates them. CREATE TABLE IF NOT
    EXISTS only handles brand-new databases, so any column added after a user's
    first run needs an explicit ALTER TABLE here.
    """
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(clips)").fetchall()}
    if "game" not in existing_cols:
        conn.execute("ALTER TABLE clips ADD COLUMN game TEXT")
    if "error_stage" not in existing_cols:
        conn.execute("ALTER TABLE clips ADD COLUMN error_stage TEXT")
    # older versions parked failures in a hidden 'error' status - move them onto
    # the Review tab. A clip with posted_at set got that far, so it failed posting.
    conn.execute(
        "UPDATE clips SET status = 'review', "
        "error_stage = CASE WHEN posted_at IS NOT NULL THEN 'post' ELSE 'convert' END, "
        "posted_at = NULL WHERE status = 'error'"
    )


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def new_id():
    return uuid.uuid4().hex[:24]


def insert_clip(conn, **fields):
    fields.setdefault("id", new_id())
    fields.setdefault("created_at", now())
    fields.setdefault("updated_at", now())
    cols = ", ".join(fields.keys())
    qs = ", ".join(["?"] * len(fields))
    with _lock:
        conn.execute(f"INSERT INTO clips ({cols}) VALUES ({qs})", list(fields.values()))
        conn.commit()
    return fields["id"]


def update_clip(conn, clip_id, **fields):
    fields["updated_at"] = now()
    sets = ", ".join(f"{k} = ?" for k in fields.keys())
    with _lock:
        conn.execute(f"UPDATE clips SET {sets} WHERE id = ?", list(fields.values()) + [clip_id])
        conn.commit()


def get_clip(conn, clip_id):
    with _lock:
        row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    return dict(row) if row else None


def get_by_filename(conn, filename):
    with _lock:
        row = conn.execute("SELECT * FROM clips WHERE original_filename = ?", (filename,)).fetchone()
    return dict(row) if row else None


def filename_status_map(conn):
    """Returns {original_filename: status} for every known clip in one query -
    used to figure out which files physically sitting in the inbox folder still
    need pipeline attention vs. have already been fully processed.
    """
    with _lock:
        rows = conn.execute("SELECT original_filename, status FROM clips").fetchall()
    return {r["original_filename"]: r["status"] for r in rows}


def list_by_status(conn, status, order="created_at DESC"):
    with _lock:
        rows = conn.execute(f"SELECT * FROM clips WHERE status = ? ORDER BY {order}", (status,)).fetchall()
    return [dict(r) for r in rows]


def counts(conn):
    with _lock:
        rows = conn.execute("SELECT status, COUNT(*) as n FROM clips GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def error_count(conn):
    with _lock:
        row = conn.execute("SELECT COUNT(*) FROM clips WHERE error_message IS NOT NULL").fetchone()
    return row[0]


def oldest_queue_item(conn):
    with _lock:
        row = conn.execute(
            "SELECT * FROM clips WHERE status = 'queue' ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def flags(clip):
    try:
        return json.loads(clip.get("flags_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def platforms(clip):
    try:
        return json.loads(clip.get("platforms_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
