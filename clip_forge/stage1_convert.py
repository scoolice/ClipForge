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
    """Raises RuntimeError with setup instructions if ffmpeg or ffprobe is missing."""
    # shutil.which() returns the program's full path, or None if it isn't on PATH.
    missing = [program for program in ("ffmpeg", "ffprobe") if shutil.which(program) is None]
    if missing:
        raise RuntimeError(
            f"{', '.join(missing)} not found on PATH. Install ffmpeg and add its bin folder "
            "to your PATH, then open a new terminal window and try again. "
            "See README.md section 1."
        )


def ffprobe_duration(path):
    """Returns the video's length in seconds, as reported by ffprobe."""
    # check=True raises CalledProcessError if ffprobe fails (e.g. not a video).
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", path],
        capture_output=True, text=True, check=True
    )
    probe_output = json.loads(result.stdout)
    return float(probe_output["format"]["duration"])


# How long to watch a new inbox file for changes before deciding it's fully copied.
SETTLE_SECONDS = 2
# Bytes read from each of the three sample points when fingerprinting a file (4 MB).
FINGERPRINT_CHUNK = 4 * 1024 * 1024


def file_fingerprint(path):
    """Identifies identical files without reading all of a multi-GB recording:
    the exact size plus samples from the start, middle and end. Copies of the same
    file ("clip.mp4" / "clip (1).mp4", the same video posted twice in Discord)
    always match; different recordings practically never do.
    """
    size = os.path.getsize(path)
    # max(0, ...) keeps the offsets valid for files smaller than one chunk.
    start_offset = 0
    middle_offset = max(0, size // 2 - FINGERPRINT_CHUNK // 2)
    end_offset = max(0, size - FINGERPRINT_CHUNK)

    hasher = hashlib.sha256(str(size).encode())
    with open(path, "rb") as video_file:
        for offset in (start_offset, middle_offset, end_offset):
            video_file.seek(offset)
            hasher.update(video_file.read(FINGERPRINT_CHUNK))
    return hasher.hexdigest()


def _backfill_fingerprints(conn, logger):
    """Fingerprints clips ingested before duplicate detection existed, so new files
    are checked against them too."""
    with db._lock:
        rows = conn.execute("SELECT id, inbox_path FROM clips WHERE content_hash IS NULL").fetchall()
    for clip_id, path in rows:
        if path and os.path.exists(path):
            try:
                db.update_clip(conn, clip_id, content_hash=file_fingerprint(path))
            except OSError as error:
                logger.warning(f"{clip_id}: couldn't fingerprint {path} - {error}")


def _file_signature(path):
    """(size, last-modified time) of a file, or None if it can't be read.
    If either value changes, something is still writing to the file."""
    try:
        file_info = os.stat(path)
        return file_info.st_size, file_info.st_mtime_ns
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
    signatures_before = {path: _file_signature(path) for path in paths}
    time.sleep(SETTLE_SECONDS)

    busy_paths = set()
    for path in paths:
        has_changed = _file_signature(path) != signatures_before[path]
        if has_changed or _open_for_writing_elsewhere(path):
            busy_paths.add(path)
    return busy_paths


def build_filter_chain(cfg):
    """Builds the ffmpeg video filters. Returns (video_filter, filter_complex):
    video_filter is used on its own when there's no overlay image;
    filter_complex (or None) also stamps the overlay image onto the video."""
    video_settings = cfg["video"]
    width = video_settings["target_width"]
    height = video_settings["target_height"]
    fps = video_settings["target_fps"]
    # scale to fill the vertical frame, then center-crop to exact target size
    video_filter = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height},fps={fps},setsar=1")

    overlay = video_settings.get("overlay_image")
    filter_complex = None
    if overlay and os.path.exists(overlay):
        position_name = video_settings.get("overlay_position", "top-left")
        margin = video_settings.get("overlay_margin", 24)
        # ffmpeg's overlay filter can do math: main_w/main_h are the video's size and
        # overlay_w/overlay_h the image's, so "main_w-overlay_w-24" means
        # "24 pixels in from the right edge".
        overlay_x, overlay_y = {
            "top-left": (margin, margin),
            "top-right": (f"main_w-overlay_w-{margin}", margin),
            "bottom-left": (margin, f"main_h-overlay_h-{margin}"),
            "bottom-right": (f"main_w-overlay_w-{margin}", f"main_h-overlay_h-{margin}"),
        }.get(position_name, (margin, margin))
        # [0:v] is the clip's video and [1:v] the overlay image (the second -i input).
        # Apply the normal filters to the clip, call the result [base], then lay
        # the image over it.
        filter_complex = (
            f"[0:v]{video_filter}[base];[base][1:v]overlay={overlay_x}:{overlay_y}"
        )
    return video_filter, filter_complex


def convert_one(cfg, logger, src_path, dst_path):
    """Converts one source video into a vertical clip at dst_path, trimming it
    if it's longer than the maximum. Returns the finished clip's length in seconds."""
    video_settings = cfg["video"]
    duration = ffprobe_duration(src_path)

    max_duration = video_settings["max_duration_seconds"]

    start_seconds = 0.0
    clip_length = duration
    if duration > max_duration:
        # "start" keeps the opening seconds; "middle" cuts equally from both ends.
        if video_settings.get("trim_strategy") == "middle":
            start_seconds = max(0.0, (duration - max_duration) / 2)
        clip_length = max_duration
        logger.info(f"{os.path.basename(src_path)}: {duration:.1f}s exceeds {max_duration}s limit, "
                    f"trimming to {start_seconds:.1f}-{start_seconds + clip_length:.1f}")

    video_filter, filter_complex = build_filter_chain(cfg)
    overlay = video_settings.get("overlay_image")

    # -y overwrites dst_path if it exists; -ss before -i seeks the input to the start time.
    command = ["ffmpeg", "-y", "-ss", f"{start_seconds:.2f}", "-i", src_path]
    if overlay and os.path.exists(overlay):
        command += ["-i", overlay, "-filter_complex", filter_complex]
    else:
        command += ["-vf", video_filter]
    command += ["-t", f"{clip_length:.2f}"]  # -t limits the output's length

    if video_settings.get("audio_loudnorm", True):
        # loudnorm evens out the volume. I = target loudness (LUFS), TP = max
        # peak level, LRA = how much the loudness may vary.
        integrated_loudness = video_settings.get("audio_loudnorm_i", -25)
        true_peak = video_settings.get("audio_loudnorm_tp", -2.0)
        loudness_range = video_settings.get("audio_loudnorm_lra", 11)
        command += ["-af", f"loudnorm=I={integrated_loudness}:TP={true_peak}:LRA={loudness_range}"]

    command += [
        "-r", str(video_settings["target_fps"]),
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.1",
        "-pix_fmt", "yuv420p",  # forces browser-compatible 8-bit 4:2:0 (avoids yuv444p/10-bit sources)
        "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart",  # moves moov atom to the front so <video> can start playback before full download
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        dst_path,
    ]
    subprocess.run(command, capture_output=True, text=True, check=True)
    return min(clip_length, duration - start_seconds)


def make_thumbnail(src_path, thumb_path, at_seconds=1.0):
    """Saves one frame of the video, at_seconds in, as a JPEG thumbnail."""
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{at_seconds:.2f}", "-i", src_path,
         "-vframes", "1", thumb_path],
        capture_output=True, text=True, check=True
    )


def run(cfg, conn):
    """Converts every new (or previously failed) video in the inbox folder.
    Returns how many clips were converted successfully."""
    logger = get_logger(cfg, "clip_forge.stage1")
    try:
        check_ffmpeg_available()
    except RuntimeError as error:
        logger.error(str(error))
        return 0

    inbox = cfg["paths"]["inbox"]
    converted_dir = cfg["paths"]["converted"]
    thumbs_dir = cfg["paths"]["thumbnails"]
    # str.endswith() accepts a tuple and matches any of its entries.
    allowed_extensions = tuple(extension.lower() for extension in cfg["video"]["allowed_extensions"])
    min_duration = cfg["video"]["min_duration_seconds"]

    files = [name for name in os.listdir(inbox) if name.lower().endswith(allowed_extensions)]
    _backfill_fingerprints(conn, logger)

    # (filename, clip_id, is_retry) - process brand-new files, and retry any
    # file whose conversion previously failed, e.g. because ffmpeg wasn't on
    # PATH yet at the time.
    to_process = []
    for filename in files:
        existing = db.get_by_filename(conn, filename)
        if existing is None:
            to_process.append((filename, db.new_id(), False))
        elif existing.get("error_stage") == "convert" and existing["status"] == "review":
            to_process.append((filename, existing["id"], True))

    # Only brand-new files might still be mid-copy; retried files have been
    # sitting in the inbox since an earlier run.
    new_paths = [os.path.join(inbox, filename) for filename, _, is_retry in to_process if not is_retry]
    if new_paths:
        activity.step(f"checking {len(new_paths)} new file(s) have finished copying")
        busy_paths = files_still_being_written(new_paths)
        for busy_path in busy_paths:
            logger.info(f"{os.path.basename(busy_path)}: still being copied into the inbox - "
                        "will pick it up on the next run")
        to_process = [item for item in to_process if os.path.join(inbox, item[0]) not in busy_paths]

    if not to_process:
        return 0

    retry_count = sum(1 for _, _, is_retry in to_process if is_retry)
    logger.info(f"found {len(to_process)} file(s) to process in inbox "
                f"({retry_count} retry(ies))")
    processed = 0
    for clip_number, (filename, clip_id, is_retry) in enumerate(to_process, 1):
        activity.step(f"converting clip {clip_number} of {len(to_process)}")
        src_path = os.path.join(inbox, filename)
        if is_retry:
            db.update_clip(conn, clip_id, status="converting")
            logger.info(f"retrying {filename} (clip id '{clip_id}')")
        else:
            try:
                fingerprint = file_fingerprint(src_path)
            except OSError as error:
                logger.warning(f"{filename}: couldn't fingerprint it for duplicate checking - {error}")
                fingerprint = None
            original = db.get_by_hash(conn, fingerprint) if fingerprint else None
            if original:
                # identical to a file we already have - don't convert, analyze and
                # risk posting the same video twice. Rejected (not dropped) so it
                # can be restored if it's wanted anyway.
                reason = (f"duplicate of '{original['original_filename']}' (identical file, "
                          f"currently {original['status']})")
                db.insert_clip(conn, id=clip_id, original_filename=filename, inbox_path=src_path,
                               status="rejected", reject_reason=reason, content_hash=fingerprint)
                logger.warning(f"{filename}: REJECTED - {reason}")
                continue
            db.insert_clip(conn, id=clip_id, original_filename=filename, inbox_path=src_path,
                           status="converting", content_hash=fingerprint)
            logger.info(f"ingested {filename} as clip id '{clip_id}'")
        try:
            duration = ffprobe_duration(src_path)
            if duration < min_duration:
                db.update_clip(conn, clip_id, status="rejected",
                                reject_reason=f"source too short ({duration:.1f}s < {min_duration}s)")
                logger.warning(f"{clip_id}: REJECTED source too short ({duration:.1f}s)")
                continue

            dst_path = os.path.join(converted_dir, f"{clip_id}.mp4")
            thumb_path = os.path.join(thumbs_dir, f"{clip_id}.jpg")
            logger.info("converting 1 clip(s)")
            logger.info(f"{clip_id}: normalizing "
                        f"({cfg['video']['target_fps']}fps, loudnorm)...")
            final_length = convert_one(cfg, logger, src_path, dst_path)
            # Grab the thumbnail 1 second in, or halfway through a very short clip.
            make_thumbnail(dst_path, thumb_path, at_seconds=min(1.0, final_length / 2))

            db.update_clip(conn, clip_id, status="converted", converted_path=dst_path,
                            thumbnail_path=thumb_path, duration_seconds=final_length,
                            error_message=None, error_stage=None)
            logger.info(f"{clip_id}: converted OK ({final_length:.1f}s)")
            processed += 1
        except Exception as error:  # noqa: BLE001
            error_text = _conversion_error(error)
            _mark_convert_failed(conn, clip_id, error_text)
            logger.error(f"{clip_id}: conversion failed - {error_text}")

    return processed


def _conversion_error(error):
    """A readable error message for a failed conversion. For an ffmpeg failure
    that's the end of its output (the last 1000 characters), where it
    explains what went wrong."""
    if isinstance(error, subprocess.CalledProcessError):
        return (error.stderr or str(error))[-1000:]
    return str(error)


def _mark_convert_failed(conn, clip_id, error_text):
    # shows on the In Pipeline tab flagged "Conversion failed" (with the Reconvert
    # button), and run() retries it automatically on every pipeline pass
    db.update_clip(conn, clip_id, status="review", error_message=error_text, error_stage="convert")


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
    except RuntimeError as error:
        logger.error(str(error))
        _mark_convert_failed(conn, clip_id, str(error))
        return False

    src_path = clip.get("inbox_path")
    if not src_path or not os.path.exists(src_path):
        message = f"original source file not found at '{src_path}' - it may have been moved or deleted"
        logger.error(f"{clip_id}: {message}")
        _mark_convert_failed(conn, clip_id, message)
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
    # Clear the error only if it was a conversion error; an unrelated error
    # (e.g. a posting failure) still needs dealing with.
    if clip.get("error_stage") == "convert":
        error_fields = {"error_message": None, "error_stage": None}
    else:
        error_fields = {}

    converted_dir = cfg["paths"]["converted"]
    thumbs_dir = cfg["paths"]["thumbnails"]
    dst_path = os.path.join(converted_dir, f"{clip_id}.mp4")
    thumb_path = os.path.join(thumbs_dir, f"{clip_id}.jpg")

    logger.info(f"{clip_id}: reconverting from source (manual reconvert)")
    try:
        final_length = convert_one(cfg, logger, src_path, dst_path)
        make_thumbnail(dst_path, thumb_path, at_seconds=min(1.0, final_length / 2))
        # **error_fields adds the dict's entries as extra keyword arguments (maybe none).
        db.update_clip(conn, clip_id, converted_path=dst_path, thumbnail_path=thumb_path,
                        duration_seconds=final_length, status=resulting_status, **error_fields)
        logger.info(f"{clip_id}: reconverted OK ({final_length:.1f}s)")
        return True
    except Exception as error:  # noqa: BLE001
        # the old converted file may now be half-overwritten, so even a queued
        # clip comes back off the queue rather than risk posting a broken video
        error_text = _conversion_error(error)
        _mark_convert_failed(conn, clip_id, error_text)
        logger.error(f"{clip_id}: reconversion failed - {error_text}")
        return False
