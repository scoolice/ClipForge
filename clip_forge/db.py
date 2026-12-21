"""Simple SQLite wrapper tracking every clip through the pipeline.

Statuses: converting -> converted -> review -> queue -> posted
                                  \\-> rejected (restorable to review)

Failures never get a status of their own. A failed clip keeps status 'review'
with error_message set and error_stage saying which step failed ('convert',
'analyze', 'quota', 'metadata', 'metadata_quota'
or 'post'), so it stays visible and fixable: on
the In Pipeline tab for processing failures, on Review for posting failures
(see review_ready()).
"""
import sqlite3
import json
import uuid
import datetime
import threading

# One connection is shared by the Flask request threads and the background
# jobs, so every query goes through this lock to keep them from interleaving.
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
    content_hash TEXT,
    approved_at TEXT,
    queue_position INTEGER,
    created_at TEXT,
    updated_at TEXT,
    posted_at TEXT,
    platforms_json TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_clips_status ON clips(status);
"""
# runs after _migrate(), once the content_hash column is guaranteed to exist
INDEXES = "CREATE INDEX IF NOT EXISTS idx_clips_hash ON clips(content_hash);"


def connect(cfg):
    """Opens the database, creating or upgrading the clips table as needed."""
    # check_same_thread=False lets other threads use this connection (we
    # serialize them with _lock instead). sqlite3.Row lets code read columns
    # by name, e.g. row["status"].
    conn = sqlite3.connect(cfg["paths"]["db"], check_same_thread=False)
    conn.row_factory = sqlite3.Row
    with _lock:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executescript(INDEXES)
        conn.commit()
    return conn


def _migrate(conn):
    """Adds columns to an existing database that predates them. CREATE TABLE IF NOT
    EXISTS only handles brand-new databases, so any column added after a user's
    first run needs an explicit ALTER TABLE here.
    """
    # PRAGMA table_info returns one row per column; index 1 is the column name.
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(clips)").fetchall()}
    if "game" not in existing_columns:
        conn.execute("ALTER TABLE clips ADD COLUMN game TEXT")
    if "error_stage" not in existing_columns:
        conn.execute("ALTER TABLE clips ADD COLUMN error_stage TEXT")
    if "content_hash" not in existing_columns:
        conn.execute("ALTER TABLE clips ADD COLUMN content_hash TEXT")
    if "approved_at" not in existing_columns:
        conn.execute("ALTER TABLE clips ADD COLUMN approved_at TEXT")
    if "queue_position" not in existing_columns:
        conn.execute("ALTER TABLE clips ADD COLUMN queue_position INTEGER")
    # clips queued before 1.2 have no position: number them oldest first, the order
    # they used to post in. Their last update is the best guess at when they were approved.
    unplaced = conn.execute("SELECT id FROM clips WHERE status = 'queue' AND queue_position IS NULL "
                            "ORDER BY created_at ASC").fetchall()
    if unplaced:
        last_position = conn.execute("SELECT COALESCE(MAX(queue_position), 0) FROM clips "
                                     "WHERE status = 'queue'").fetchone()[0]
        for position, row in enumerate(unplaced, start=last_position + 1):
            conn.execute("UPDATE clips SET queue_position = ?, "
                         "approved_at = COALESCE(approved_at, updated_at) WHERE id = ?", (position, row[0]))
    # versions before 1.1 marked dry-run "posts" as posted even though nothing was
    # uploaded - hand those clips back to Review (they're fully processed)
    for row in conn.execute("SELECT id, platforms_json FROM clips WHERE status = 'posted'").fetchall():
        try:
            results_by_platform = json.loads(row[1] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        was_only_dry_run = bool(results_by_platform) and all(
            (result or {}).get("info") == "dry_run" for result in results_by_platform.values()
        )
        if was_only_dry_run:
            conn.execute("UPDATE clips SET status = 'review', posted_at = NULL, platforms_json = '{}' "
                         "WHERE id = ?", (row[0],))
    # older versions parked failures in a hidden 'error' status - make them visible
    # again. A clip with posted_at set got that far, so it failed posting.
    conn.execute(
        "UPDATE clips SET status = 'review', "
        "error_stage = CASE WHEN posted_at IS NOT NULL THEN 'post' ELSE 'convert' END, "
        "posted_at = NULL WHERE status = 'error'"
    )


def now():
    """The current local time as text, e.g. "2026-12-20T19:00:00"."""
    return datetime.datetime.now().isoformat(timespec="seconds")


def new_id():
    """A random 24-character id for a new clip."""
    return uuid.uuid4().hex[:24]


def insert_clip(conn, **fields):
    """Adds a clip row from keyword arguments named after columns, e.g.
    insert_clip(conn, original_filename="a.mp4", status="converting").
    Returns the new clip's id."""
    fields.setdefault("id", new_id())
    fields.setdefault("created_at", now())
    fields.setdefault("updated_at", now())
    column_list = ", ".join(fields.keys())
    # One "?" per value: sqlite3 fills them in safely, so values never need quoting.
    placeholders = ", ".join(["?"] * len(fields))
    with _lock:
        conn.execute(f"INSERT INTO clips ({column_list}) VALUES ({placeholders})", list(fields.values()))
        conn.commit()
    return fields["id"]


def update_clip(conn, clip_id, **fields):
    """Sets the given columns on one clip, e.g. update_clip(conn, id, status="queue")."""
    fields["updated_at"] = now()
    set_clauses = ", ".join(f"{column} = ?" for column in fields.keys())
    with _lock:
        conn.execute(f"UPDATE clips SET {set_clauses} WHERE id = ?", list(fields.values()) + [clip_id])
        conn.commit()


def get_clip(conn, clip_id):
    with _lock:
        row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    return dict(row) if row else None


def get_by_hash(conn, content_hash):
    """The earliest clip made from an identical file, if any."""
    with _lock:
        row = conn.execute("SELECT * FROM clips WHERE content_hash = ? ORDER BY created_at ASC LIMIT 1",
                           (content_hash,)).fetchone()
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
    return {row["original_filename"]: row["status"] for row in rows}


def list_by_status(conn, status, order="created_at DESC"):
    # order is pasted into the SQL text, so it must only ever come from our own code.
    with _lock:
        rows = conn.execute(f"SELECT * FROM clips WHERE status = ? ORDER BY {order}", (status,)).fetchall()
    return [dict(row) for row in rows]


def counts(conn):
    """Returns {status: number of clips} for every status in use."""
    with _lock:
        rows = conn.execute("SELECT status, COUNT(*) as n FROM clips GROUP BY status").fetchall()
    return {row["status"]: row["n"] for row in rows}


# error stages that mean the clip hasn't made it all the way through processing
# yet. A posting failure doesn't count: that clip was fully processed and needs
# re-approving on the Review tab.
_UNFINISHED_ERROR_STAGES = ("convert", "analyze", "quota", "metadata", "metadata_quota")


def review_ready(clip):
    """True once a clip has been converted, analyzed and given captions, with no
    processing failure outstanding - i.e. it belongs on the Review tab rather
    than In Pipeline."""
    is_converted = bool(clip.get("converted_path"))
    is_analyzed = clip.get("score") is not None or bool(clip.get("description"))
    has_captions = bool(clip.get("title"))
    has_processing_error = bool(clip.get("error_message")) and clip.get("error_stage") in _UNFINISHED_ERROR_STAGES
    return (clip["status"] == "review"
            and is_converted
            and is_analyzed
            and has_captions
            and not has_processing_error)


def review_and_pipeline(conn):
    """Returns (ready_for_review, in_pipeline). In Pipeline holds every clip
    still being processed - converting, waiting for analysis or captions, or
    stuck on a failure at one of those steps."""
    with _lock:
        rows = conn.execute(
            "SELECT * FROM clips WHERE status IN ('converting', 'converted', 'review') "
            "ORDER BY created_at DESC"
        ).fetchall()
    ready, in_pipeline = [], []
    for row in rows:
        clip = dict(row)
        if review_ready(clip):
            ready.append(clip)
        else:
            in_pipeline.append(clip)
    return ready, in_pipeline


ERROR_STAGE_LABELS = {"convert": "Conversion failed", "analyze": "Analysis failed",
                      "metadata": "Caption generation failed", "post": "Posting failed",
                      "quota": "Waiting for Gemini quota",
                      "metadata_quota": "Waiting for Gemini quota (captions)"}


# A rejected or posted clip may still carry the error it once had, but it's been
# dealt with, so it no longer counts as an outstanding error.
_OPEN_ERROR_SQL = ("error_message IS NOT NULL "
                   "AND status NOT IN ('rejected', 'posted')")


def error_count(conn):
    with _lock:
        row = conn.execute(f"SELECT COUNT(*) FROM clips WHERE {_OPEN_ERROR_SQL}").fetchone()
    return row[0]


def open_errors(conn):
    with _lock:
        rows = conn.execute(
            f"SELECT * FROM clips WHERE {_OPEN_ERROR_SQL} ORDER BY updated_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


_QUEUE_ORDER = "queue_position ASC, created_at ASC"


def list_queue(conn):
    """The queue in posting order - the first clip is the next one posted."""
    return list_by_status(conn, "queue", order=_QUEUE_ORDER)


def next_queue_item(conn):
    with _lock:
        row = conn.execute(
            f"SELECT * FROM clips WHERE status = 'queue' ORDER BY {_QUEUE_ORDER} LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def queue_end_position(conn, top=False):
    """A position just past the end of the queue, or before the start with top=True."""
    # Positions can go to 0 or below when clips are moved to the top; only their order matters.
    position_sql = "MIN(queue_position) - 1" if top else "MAX(queue_position) + 1"
    with _lock:
        row = conn.execute(f"SELECT COALESCE({position_sql}, 1) FROM clips WHERE status = 'queue'").fetchone()
    return row[0]


def reorder_queue(conn, ordered_ids):
    """Puts the given queued clips in the given order. They keep the slots they
    already hold in the queue, so reordering the clips visible through a filter
    leaves the hidden ones where they are."""
    queue_ids = [clip["id"] for clip in list_queue(conn)]

    # dict.fromkeys() drops duplicate ids while keeping the order; ids that are
    # no longer in the queue are skipped.
    ordered_ids = [clip_id for clip_id in dict.fromkeys(ordered_ids) if clip_id in queue_ids]

    # Find the slots these clips occupy now, then refill those same slots in the new order.
    slots = sorted(queue_ids.index(clip_id) for clip_id in ordered_ids)
    for slot, clip_id in zip(slots, ordered_ids):
        queue_ids[slot] = clip_id

    with _lock:
        for position, clip_id in enumerate(queue_ids, start=1):
            conn.execute("UPDATE clips SET queue_position = ? WHERE id = ?", (position, clip_id))
        conn.commit()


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
