"""Stage 1: scan the inbox folder, convert new videos to vertical 1080x1920,
30fps, loudness-normalized clips trimmed to the configured duration window.
"""
import os
import json
import time
import hashlib
import subprocess
import shutil

import activity
import db
from logger import get_logger


def check_ffmpeg_available():
    missing = [exe for exe in ("ffmpeg", "ffprobe") if shutil.which(exe) is None]
    if missing:
        raise RuntimeError(
            f"{', '.join(missing)} not found on PATH. Install ffmpeg and add its bin folder "
            "to your PATH, then open a new terminal window and try again. "
            "See README.md section 1."
        )


def ffprobe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", path],
        capture_output=True, text=True, check=True
    )
    data = json.loads(out.stdout)
    return float(data["format"]["duration"])


SETTLE_SECONDS = 2
FINGERPRINT_CHUNK = 4 * 1024 * 1024


def file_fingerprint(path):
    """Identifies identical files without reading all of a multi-GB recording:
    the exact size plus samples from the start, middle and end. Copies of the same
    file ("clip.mp4" / "clip (1).mp4", the same video posted twice in Discord)
    always match; different recordings practically never do.
    """
    size = os.path.getsize(path)
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        for offset in (0, max(0, size // 2 - FINGERPRINT_CHUNK // 2), max(0, size - FINGERPRINT_CHUNK)):
            f.seek(offset)
            h.update(f.read(FINGERPRINT_CHUNK))
    return h.hexdigest()


def _backfill_fingerprints(conn, logger):
    """Fingerprints clips ingested before duplicate detection existed, so new files
    are checked against them too."""
    with db._lock:
        rows = conn.execute("SELECT id, inbox_path FROM clips WHERE content_hash IS NULL").fetchall()
    for clip_id, path in rows:
        if path and os.path.exists(path):
            try:
                db.update_clip(conn, clip_id, content_hash=file_fingerprint(path))
            except OSError as e:
                logger.warning(f"{clip_id}: couldn't fingerprint {path} - {e}")


def _file_signature(path):
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _open_for_writing_elsewhere(path):
    # Windows: a program still writing a file (e.g. an Explorer copy) normally holds
    # it without write-sharing, so opening it for writing here fails. On other
    # systems this always succeeds and the size/mtime check does the work.
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return os.access(path, os.W_OK)  # a read-only file isn't "busy", just read-only
    except OSError:
        return True


def files_still_being_written(paths):
    """Returns the subset of paths that look like they're still being copied or
    downloaded into the inbox: size/mtime changed over a short wait, or another
    program still has the file open for writing. Converting a half-copied file
    either fails or, worse, silently produces a truncated clip.
    """
    before = {p: _file_signature(p) for p in paths}
    time.sleep(SETTLE_SECONDS)
    return {p for p in paths
            if _file_signature(p) != before[p] or _open_for_writing_elsewhere(p)}


def build_filter_chain(cfg):
    v = cfg["video"]
    w, h, fps = v["target_width"], v["target_height"], v["target_fps"]
    # scale to fill the vertical frame, then center-crop to exact target size
    vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps},setsar=1"

    overlay = v.get("overlay_image")
    filter_complex = None
    if overlay and os.path.exists(overlay):
        pos = v.get("overlay_position", "top-left")
        margin = v.get("overlay_margin", 24)
        xy = {
            "top-left": (margin, margin),
            "top-right": (f"main_w-overlay_w-{margin}", margin),
            "bottom-left": (margin, f"main_h-overlay_h-{margin}"),
            "bottom-right": (f"main_w-overlay_w-{margin}", f"main_h-overlay_h-{margin}"),
        }.get(pos, (margin, margin))
        filter_complex = (
            f"[0:v]{vf}[base];[base][1:v]overlay={xy[0]}:{xy[1]}"
        )
    return vf, filter_complex


def convert_one(cfg, logger, src_path, dst_path):
    v = cfg["video"]
    duration = ffprobe_duration(src_path)

    max_d = v["max_duration_seconds"]
    min_d = v["min_duration_seconds"]

    start = 0.0
    clip_len = duration
    if duration > max_d:
        if v.get("trim_strategy") == "middle":
            start = max(0.0, (duration - max_d) / 2)
        clip_len = max_d
        logger.info(f"{os.path.basename(src_path)}: {duration:.1f}s exceeds {max_d}s limit, "
                    f"trimming to {start:.1f}-{start + clip_len:.1f}")

    vf, filter_complex = build_filter_chain(cfg)
    overlay = v.get("overlay_image")

    cmd = ["ffmpeg", "-y", "-ss", f"{start:.2f}", "-i", src_path]
    if overlay and os.path.exists(overlay):
        cmd += ["-i", overlay, "-filter_complex", filter_complex]
    else:
        cmd += ["-vf", vf]
    cmd += ["-t", f"{clip_len:.2f}"]

    if v.get("audio_loudnorm", True):
        i = v.get("audio_loudnorm_i", -25)
        tp = v.get("audio_loudnorm_tp", -2.0)
        lra = v.get("audio_loudnorm_lra", 11)
        cmd += ["-af", f"loudnorm=I={i}:TP={tp}:LRA={lra}"]

    cmd += [
        "-r", str(v["target_fps"]),
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.1",
        "-pix_fmt", "yuv420p",  # forces browser-compatible 8-bit 4:2:0 (avoids yuv444p/10-bit sources)
        "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart",  # moves moov atom to the front so <video> can start playback before full download
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        dst_path,
    ]
    subprocess.run(cmd, capture_output=True, text=True, check=True)
    return min(clip_len, duration - start)


def make_thumbnail(src_path, thumb_path, at_seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{at_seconds:.2f}", "-i", src_path,
         "-vframes", "1", thumb_path],
        capture_output=True, text=True, check=True
    )


def run(cfg, conn):
    logger = get_logger(cfg, "clip_forge.stage1")
    try:
        check_ffmpeg_available()
    except RuntimeError as e:
        logger.error(str(e))
        return 0

    inbox = cfg["paths"]["inbox"]
    converted_dir = cfg["paths"]["converted"]
    thumbs_dir = cfg["paths"]["thumbnails"]
    exts = tuple(e.lower() for e in cfg["video"]["allowed_extensions"])
    min_d = cfg["video"]["min_duration_seconds"]

    files = [f for f in os.listdir(inbox) if f.lower().endswith(exts)]
    _backfill_fingerprints(conn, logger)

    # (filename, clip_id, is_retry) - process brand-new files, and retry any
    # file whose conversion previously failed, e.g. because ffmpeg wasn't on
    # PATH yet at the time.
    to_process = []
    for fname in files:
        existing = db.get_by_filename(conn, fname)
        if existing is None:
            to_process.append((fname, db.new_id(), False))
        elif existing.get("error_stage") == "convert" and existing["status"] == "review":
            to_process.append((fname, existing["id"], True))

    new_paths = [os.path.join(inbox, f) for f, _, is_retry in to_process if not is_retry]
    if new_paths:
        activity.step(f"checking {len(new_paths)} new file(s) have finished copying")
        busy = files_still_being_written(new_paths)
        for p in busy:
            logger.info(f"{os.path.basename(p)}: still being copied into the inbox - "
                        "will pick it up on the next run")
        to_process = [t for t in to_process if os.path.join(inbox, t[0]) not in busy]

    if not to_process:
        return 0

    logger.info(f"found {len(to_process)} file(s) to process in inbox "
                f"({sum(1 for _, _, r in to_process if r)} retry(ies))")
    processed = 0
    for n, (fname, clip_id, is_retry) in enumerate(to_process, 1):
        activity.step(f"converting clip {n} of {len(to_process)}")
        src_path = os.path.join(inbox, fname)
        if is_retry:
            db.update_clip(conn, clip_id, status="converting")
            logger.info(f"retrying {fname} (clip id '{clip_id}')")
        else:
            try:
                fingerprint = file_fingerprint(src_path)
            except OSError as e:
                logger.warning(f"{fname}: couldn't fingerprint it for duplicate checking - {e}")
                fingerprint = None
            original = db.get_by_hash(conn, fingerprint) if fingerprint else None
            if original:
                # identical to a file we already have - don't convert, analyze and
                # risk posting the same video twice. Rejected (not dropped) so it
                # can be restored if it's wanted anyway.
                reason = (f"duplicate of '{original['original_filename']}' (identical file, "
                          f"currently {original['status']})")
                db.insert_clip(conn, id=clip_id, original_filename=fname, inbox_path=src_path,
                               status="rejected", reject_reason=reason, content_hash=fingerprint)
                logger.warning(f"{fname}: REJECTED - {reason}")
                continue
            db.insert_clip(conn, id=clip_id, original_filename=fname, inbox_path=src_path,
                           status="converting", content_hash=fingerprint)
            logger.info(f"ingested {fname} as clip id '{clip_id}'")
        try:
            duration = ffprobe_duration(src_path)
            if duration < min_d:
                db.update_clip(conn, clip_id, status="rejected",
                                reject_reason=f"source too short ({duration:.1f}s < {min_d}s)")
                logger.warning(f"{clip_id}: REJECTED source too short ({duration:.1f}s)")
                continue

            dst_path = os.path.join(converted_dir, f"{clip_id}.mp4")
            thumb_path = os.path.join(thumbs_dir, f"{clip_id}.jpg")
            logger.info(f"converting 1 clip(s)")
            logger.info(f"{clip_id}: normalizing "
                        f"({cfg['video']['target_fps']}fps, loudnorm)...")
            final_len = convert_one(cfg, logger, src_path, dst_path)
            make_thumbnail(dst_path, thumb_path, at_seconds=min(1.0, final_len / 2))

            db.update_clip(conn, clip_id, status="converted", converted_path=dst_path,
                            thumbnail_path=thumb_path, duration_seconds=final_len,
                            error_message=None, error_stage=None)
            logger.info(f"{clip_id}: converted OK ({final_len:.1f}s)")
            processed += 1
        except Exception as e:  # noqa: BLE001
            err = _conversion_error(e)
            _mark_convert_failed(conn, clip_id, err)
            logger.error(f"{clip_id}: conversion failed - {err}")

    return processed


def _conversion_error(e):
    if isinstance(e, subprocess.CalledProcessError):
        return (e.stderr or str(e))[-1000:]
    return str(e)


def _mark_convert_failed(conn, clip_id, err):
    # shows on the In Pipeline tab flagged "Conversion failed" (with the Reconvert
    # button), and run() retries it automatically on every pipeline pass
    db.update_clip(conn, clip_id, status="review", error_message=err, error_stage="convert")


def reconvert_clip(cfg, conn, clip_id):
    """Re-run ffmpeg on one specific clip from its original source file, using
    the current encoding settings. Used by the dashboard's "Reconvert" button
    when a clip's video needs to be regenerated (e.g. an encoding setting
    changed, or an earlier conversion produced an unplayable file) without
    losing the clip's title/caption/tags or its place in the review pipeline.
    """
    logger = get_logger(cfg, "clip_forge.stage1")
    clip = db.get_clip(conn, clip_id)
    if not clip:
        logger.error(f"reconvert requested for unknown clip id '{clip_id}'")
        return False

    try:
        check_ffmpeg_available()
    except RuntimeError as e:
        logger.error(str(e))
        _mark_convert_failed(conn, clip_id, str(e))
        return False

    src_path = clip.get("inbox_path")
    if not src_path or not os.path.exists(src_path):
        msg = f"original source file not found at '{src_path}' - it may have been moved or deleted"
        logger.error(f"{clip_id}: {msg}")
        _mark_convert_failed(conn, clip_id, msg)
        return False

    # A clip that was never analyzed (its first conversion failed, or it was
    # rejected as too short) goes to 'converted' so stage 2 picks it up.
    # Otherwise it stays on the tab it's on (review/queue/rejected).
    prior_status = clip.get("status")
    never_analyzed = clip.get("score") is None and not clip.get("description")
    if never_analyzed:
        resulting_status = "converted"
    elif prior_status == "converting":
        resulting_status = "review"
    else:
        resulting_status = prior_status
    error_fields = {"error_message": None, "error_stage": None} \
        if clip.get("error_stage") == "convert" else {}

    converted_dir = cfg["paths"]["converted"]
    thumbs_dir = cfg["paths"]["thumbnails"]
    dst_path = os.path.join(converted_dir, f"{clip_id}.mp4")
    thumb_path = os.path.join(thumbs_dir, f"{clip_id}.jpg")

    logger.info(f"{clip_id}: reconverting from source (manual reconvert)")
    try:
        final_len = convert_one(cfg, logger, src_path, dst_path)
        make_thumbnail(dst_path, thumb_path, at_seconds=min(1.0, final_len / 2))
        db.update_clip(conn, clip_id, converted_path=dst_path, thumbnail_path=thumb_path,
                        duration_seconds=final_len, status=resulting_status, **error_fields)
        logger.info(f"{clip_id}: reconverted OK ({final_len:.1f}s)")
        return True
    except Exception as e:  # noqa: BLE001
        # the old converted file may now be half-overwritten, so even a queued
        # clip comes back off the queue rather than risk posting a broken video
        err = _conversion_error(e)
        _mark_convert_failed(conn, clip_id, err)
        logger.error(f"{clip_id}: reconversion failed - {err}")
        return False
