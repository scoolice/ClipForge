"""The Clip Forge web dashboard (Flask). Run it with:  python app.py

It serves the Review / Queue / Settings pages, runs pipeline jobs in background
threads when buttons are clicked, and (when started this way) schedules the
regular pipeline run and the daily post.
"""
import os
import re
import json
# Imported under other names because this file has a page function called
# queue() and uses "platform" as a word for YouTube/TikTok/etc.
import queue as queue_mod
import threading
import platform as plat

from flask import (Flask, render_template, jsonify, request, send_from_directory,
                    redirect, url_for, Response, flash, session)

import activity
import config as cfgmod
import config_fields
import db
from logger import get_logger, tail_log, subscribe, unsubscribe
import pipeline

app = Flask(__name__)
# Flask signs the browser session cookie with this. A random key works, but
# it changes on every restart, which clears every browser's session state.
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(24).hex()
CFG = cfgmod.load_config()
CONN = db.connect(CFG)
LOGGER = get_logger(CFG, "clip_forge.app")

_run_lock = threading.Lock()
_config_write_lock = threading.Lock()
SCHEDULER = None  # BackgroundScheduler, started in __main__


def _exclusive(fn, *, wait=True, label="job"):
    """Runs fn under _run_lock so only one pipeline-touching job runs at a time,
    whether it came from a dashboard button or the scheduler. Two overlapping
    runs would otherwise pick up the same clips and convert/analyze them twice.
    With wait=False the job is skipped if something else is already running.
    """
    if not _run_lock.acquire(blocking=wait):
        LOGGER.info(f"{label} skipped - another pipeline job is already running")
        return
    activity.begin(label)
    try:
        fn()
    finally:
        activity.end()
        _run_lock.release()


def _activity_state():
    """What the dashboard's Running/Idle indicator shows."""
    state = {"job": activity.snapshot(), "next_run": None, "next_post": None}
    if SCHEDULER is not None:
        for key, job_id in (("next_run", "pipeline_run"), ("next_post", "daily_post")):
            job = SCHEDULER.get_job(job_id)
            if job and job.next_run_time:
                state[key] = job.next_run_time.isoformat()
    return state


def _in_background(fn, **kwargs):
    """Runs fn through _exclusive on a new thread, so the web request that
    asked for it can return straight away. kwargs go to _exclusive (e.g. label)."""
    # daemon=True: this thread won't keep the program alive when Clip Forge exits.
    threading.Thread(target=_exclusive, args=(fn,), kwargs=kwargs, daemon=True).start()


def _schedule_settings(cfg):
    """The settings the scheduled jobs depend on, so a change can be detected."""
    return (cfg["pipeline"]["run_interval_minutes"], cfg["posting"]["daily_time"],
            cfg["posting"]["timezone"])


def _schedule_jobs():
    """(Re)creates the scheduled jobs from the current CFG. Runs at startup and
    again whenever a Settings save changes the interval, post time or timezone,
    so those take effect without a restart.
    """
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    interval, daily_time, timezone = _schedule_settings(CFG)
    post_hour, post_minute = daily_time.split(":")  # "19:00" -> "19", "00"
    # the scheduled pipeline run is skipped if a manual one is already going (it's
    # doing the same work), but the daily post waits its turn so it never gets lost
    SCHEDULER.add_job(lambda: _exclusive(lambda: pipeline.run_all(CFG, CONN), wait=False,
                                         label="scheduled pipeline run"),
                      IntervalTrigger(minutes=interval), id="pipeline_run", replace_existing=True)
    # misfire_grace_time=3600: if the computer was asleep at post time, still
    # post when it wakes up, as long as it's within an hour.
    SCHEDULER.add_job(lambda: _exclusive(lambda: pipeline.run_post(CFG, CONN), label="daily post"),
                      CronTrigger(hour=int(post_hour), minute=int(post_minute), timezone=timezone),
                      id="daily_post", replace_existing=True, misfire_grace_time=3600)
    LOGGER.info(f"schedule: pipeline every {interval} min, daily post at {daily_time} {timezone}")


def counts_full():
    """The clip counts shown on every page's tab bar."""
    status_counts = db.counts(CONN)
    ready, in_pipeline = db.review_and_pipeline(CONN)
    return {
        "inbox": _pending_inbox_count(),
        "pipeline": len(in_pipeline),
        "review": len(ready),
        "queue": status_counts.get("queue", 0),
        "posted": status_counts.get("posted", 0),
        "rejected": status_counts.get("rejected", 0),
        "errors": db.error_count(CONN),
    }


def _pending_inbox_count():
    """Counts inbox files the pipeline hasn't ingested yet. Files that have been
    processed stay on disk (needed for the Reconvert button) but shouldn't keep
    inflating this count forever. Failed conversions are already counted on the
    In Pipeline tab and under Errors, so they aren't counted again here.
    """
    inbox_dir = CFG["paths"]["inbox"]
    if not os.path.isdir(inbox_dir):
        return 0
    allowed_extensions = tuple(extension.lower() for extension in CFG["video"]["allowed_extensions"])
    status_map = db.filename_status_map(CONN)
    pending_count = 0
    for filename in os.listdir(inbox_dir):
        if filename.lower().endswith(allowed_extensions) and filename not in status_map:
            pending_count += 1
    return pending_count


@app.route("/")
def dashboard():
    return render_template("dashboard.html", counts=counts_full(), cfg=CFG)


@app.route("/api/status")
def api_status():
    return jsonify({"counts": counts_full(), "log": tail_log(CFG, 60), "activity": _activity_state()})


@app.route("/api/stream")
def api_stream():
    """Server-Sent Events stream: pushes new log lines the instant they're
    logged, plus a counts snapshot whenever the counts change. Used by the
    dashboard for real-time updates instead of polling.
    """
    # Each event is a line "data: <json>" followed by a blank line; that's the
    # Server-Sent Events format the browser's EventSource understands.
    # This is a generator: every "yield" sends one event to the browser right away,
    # and the loop keeps running for as long as the page stays open.
    def generate_events():
        log_lines = subscribe()
        try:
            # prime the client with what's already on screen worth of history + current counts
            yield f"data: {json.dumps({'type': 'counts', 'counts': counts_full()})}\n\n"
            for line in tail_log(CFG, 60):
                yield f"data: {json.dumps({'type': 'log', 'line': line})}\n\n"

            last_counts = None
            last_activity = None
            while True:
                # Wait up to 5 seconds for a new log line, then check whether the
                # counts or activity changed either way.
                try:
                    line = log_lines.get(timeout=5)
                    yield f"data: {json.dumps({'type': 'log', 'line': line})}\n\n"
                except queue_mod.Empty:
                    pass
                current_counts = counts_full()
                if current_counts != last_counts:
                    last_counts = current_counts
                    yield f"data: {json.dumps({'type': 'counts', 'counts': current_counts})}\n\n"
                current_activity = _activity_state()
                if current_activity != last_activity:
                    last_activity = current_activity
                    yield f"data: {json.dumps({'type': 'activity', 'activity': current_activity})}\n\n"
        except GeneratorExit:
            pass  # the browser closed the page
        finally:
            unsubscribe(log_lines)

    return Response(generate_events(), mimetype="text/event-stream",
                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/run-pipeline", methods=["POST"])
def api_run_pipeline():
    _in_background(lambda: pipeline.run_all(CFG, CONN), label="pipeline run")
    return jsonify({"ok": True})


@app.route("/api/force-post", methods=["POST"])
def api_force_post():
    _in_background(lambda: pipeline.run_post(CFG, CONN, force=True), label="force post")
    return jsonify({"ok": True})


@app.route("/api/open-inbox", methods=["POST"])
def api_open_inbox():
    path = CFG["paths"]["inbox"]
    try:
        if plat.system() == "Windows":
            os.startfile(path)  # type: ignore[attr-defined]
        elif plat.system() == "Darwin":
            os.system(f'open "{path}"')
        else:
            os.system(f'xdg-open "{path}"')
        return jsonify({"ok": True})
    except Exception as error:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(error)}), 500


@app.route("/clip/<clip_id>/reconvert", methods=["POST"])
def clip_reconvert(clip_id):
    import stage1_convert
    import stage2_analyze
    import stage3_metadata

    def _run():
        if not stage1_convert.reconvert_clip(CFG, CONN, clip_id):
            return
        # a clip that had never been analyzed comes back as 'converted' - analyze
        # it now instead of leaving it out of sight until the next scheduled run
        clip = db.get_clip(CONN, clip_id)
        if clip and clip["status"] == "converted":
            stage2_analyze.reanalyze_clip(CFG, CONN, clip_id)
            stage3_metadata.run(CFG, CONN)
    _in_background(_run, label="reconvert")
    return redirect(request.referrer or url_for("review"))


@app.route("/clip/<clip_id>/reanalyze", methods=["POST"])
def clip_reanalyze(clip_id):
    import stage2_analyze
    _in_background(lambda: stage2_analyze.reanalyze_clip(CFG, CONN, clip_id), label="re-analyze")
    return redirect(request.referrer or url_for("review"))


def _back(default="review"):
    # Review-card actions are used from both Review and In Pipeline - return to
    # whichever page the button was clicked on
    return redirect(request.referrer or url_for(default))


@app.route("/review")
def review():
    clips, in_pipeline = db.review_and_pipeline(CONN)
    for clip in clips:
        clip["flags"] = db.flags(clip)
    return render_template("review.html", clips=clips, pipeline_count=len(in_pipeline),
                            counts=counts_full(), title_max=CFG["metadata"]["title_max_chars"])


@app.route("/pipeline")
def in_pipeline():
    _, clips = db.review_and_pipeline(CONN)
    for clip in clips:
        clip["flags"] = db.flags(clip)
    return render_template("pipeline.html", clips=clips, counts=counts_full(),
                            title_max=CFG["metadata"]["title_max_chars"])


def _review_form_updates(clip):
    """The fields a Review card submits: the captions, plus the AI analysis
    (game, score, flags, description) when the card's "Edit AI analysis"
    section was included - for correcting the AI when it gets something wrong.
    """
    form = request.form
    updates = {field: form.get(field, "") for field in ("title", "caption", "hashtags", "youtube_tags")}
    if not form.get("ai_fields"):
        return updates

    updates["game"] = form.get("game", "").strip()
    updates["description"] = form.get("description", "").strip()
    score = form.get("score", "").strip()
    if not score:
        updates["score"] = None
    else:
        try:
            # Round to a whole number and keep it within 0-10.
            updates["score"] = max(0, min(10, round(float(score))))
        except ValueError:
            flash(f"Score {score!r} isn't a number, so it was left at {clip.get('score')}.", "error")
    # A checkbox is only sent with the form when it's ticked.
    flags = db.flags(clip)
    flags.update(music="flag_music" in form, voice="flag_voice" in form,
                 dark_footage="flag_dark" in form)
    updates["flags_json"] = json.dumps(flags)

    old_game = clip.get("game") or ""
    if updates["game"] != old_game:
        LOGGER.info(f"{clip['id']}: game corrected by hand {old_game!r} -> {updates['game']!r}")
    return updates


@app.route("/review/<clip_id>/save", methods=["POST"])
def review_save(clip_id):
    clip = db.get_clip(CONN, clip_id)
    if not clip:
        return _back()
    updates = _review_form_updates(clip)
    db.update_clip(CONN, clip_id, **updates)
    if "game" in updates and updates["game"] != (clip.get("game") or ""):
        flash(f"Game changed to {updates['game'] or '(blank)'}. The title and tags were written for "
              f"{clip.get('game') or 'the old game'} - click Regenerate Captions to rewrite them.", "success")
    return _back()


@app.route("/review/<clip_id>/approve", methods=["POST"])
def review_approve(clip_id):
    clip = db.get_clip(CONN, clip_id)
    if not clip:
        return _back()
    has_playable_video = (clip.get("error_stage") != "convert"
                          and bool(clip.get("converted_path"))
                          and os.path.exists(clip["converted_path"]))
    if not has_playable_video:
        LOGGER.warning(f"{clip_id}: can't approve - it has no playable converted video yet, "
                       "Reconvert it first")
        return _back()
    # approving is the user's call that the clip is good to go, so any analysis,
    # caption or posting error flagged on it counts as handled
    db.update_clip(CONN, clip_id, **_review_form_updates(clip),
                    status="queue", error_message=None, error_stage=None,
                    approved_at=db.now(), queue_position=db.queue_end_position(CONN))
    LOGGER.info(f"{clip_id}: approved from dashboard -> queue")
    return _back()


@app.route("/review/<clip_id>/reject", methods=["POST"])
def review_reject(clip_id):
    db.update_clip(CONN, clip_id, status="rejected", reject_reason="manually rejected from dashboard")
    LOGGER.info(f"{clip_id}: manually rejected from dashboard")
    return _back()


@app.route("/review/<clip_id>/regenerate", methods=["POST"])
def review_regenerate(clip_id):
    import stage3_metadata
    clip = db.get_clip(CONN, clip_id)
    if clip:
        # save the card first, so a corrected game/description is what the
        # new captions get written from
        updates = _review_form_updates(clip)
        updates["title"] = None
        db.update_clip(CONN, clip_id, **updates)
        if not db.get_clip(CONN, clip_id).get("description"):
            flash("Captions are written from the clip's description, and it's empty - "
                  "add one under Edit AI analysis (or Re-analyze) first.", "error")
            return _back()
        _in_background(lambda: stage3_metadata.run(CFG, CONN), label="regenerate captions")
    return _back()


# one-off sorts for the Queue page's "Sort queue" menu: (label, key, highest first)
QUEUE_SORTS = {
    "score_desc": ("Highest score first", lambda c: c.get("score") or 0, True),
    "score_asc": ("Lowest score first", lambda c: c.get("score") or 0, False),
    "duration_asc": ("Shortest first", lambda c: c.get("duration_seconds") or 0, False),
    "duration_desc": ("Longest first", lambda c: c.get("duration_seconds") or 0, True),
    "approved_asc": ("Oldest approval first", lambda c: c.get("approved_at") or "", False),
    "approved_desc": ("Newest approval first", lambda c: c.get("approved_at") or "", True),
}


def _float_arg(name):
    """A number from the page address (?name=...), or None if missing or not a number."""
    try:
        return float(request.args[name])
    except (KeyError, ValueError):
        return None


def _queue_filters():
    """The Queue page's filter values from the query string (None = not set)."""
    return {
        "score_min": _float_arg("score_min"), "score_max": _float_arg("score_max"),
        "dur_min": _float_arg("dur_min"), "dur_max": _float_arg("dur_max"),
        "approved_from": request.args.get("approved_from") or None,
        "approved_to": request.args.get("approved_to") or None,
    }


def _matches(clip, filters):
    """True if the clip passes every filter that's set (see _queue_filters)."""
    score = clip.get("score") or 0
    duration = clip.get("duration_seconds") or 0
    # approved_at looks like "2026-12-20T19:00:00"; the first 10 characters are the
    # date, and dates in this format compare correctly as plain text.
    approved_day = (clip.get("approved_at") or "")[:10]

    if filters["score_min"] is not None and score < filters["score_min"]:
        return False
    if filters["score_max"] is not None and score > filters["score_max"]:
        return False
    if filters["dur_min"] is not None and duration < filters["dur_min"]:
        return False
    if filters["dur_max"] is not None and duration > filters["dur_max"]:
        return False
    if filters["approved_from"] and approved_day < filters["approved_from"]:
        return False
    if filters["approved_to"] and approved_day > filters["approved_to"]:
        return False
    return True


@app.route("/queue")
def queue():
    import poster
    all_clips = db.list_queue(CONN)  # posting order - the daily post takes the first
    for position, clip in enumerate(all_clips, start=1):
        clip["position"] = position
    filters = _queue_filters()
    clips = [clip for clip in all_clips if _matches(clip, filters)]
    is_filtered = any(value is not None for value in filters.values())
    sort_labels = {sort_id: sort[0] for sort_id, sort in QUEUE_SORTS.items()}
    enabled_platforms = [platform for platform in poster.setup_status(CFG) if platform["enabled"]]
    return render_template("queue.html", clips=clips, total=len(all_clips), filters=filters,
                            filtered=is_filtered,
                            sorts=sort_labels, counts=counts_full(),
                            platforms=enabled_platforms,
                            dry_run=CFG["posting"].get("dry_run", True))


@app.route("/queue/reorder", methods=["POST"])
def queue_reorder():
    """Saves a drag-and-drop or arrow-button reorder from the Queue page."""
    # silent=True returns None instead of raising if the body isn't valid JSON.
    ids = (request.get_json(silent=True) or {}).get("ids") or []
    db.reorder_queue(CONN, [str(clip_id) for clip_id in ids])
    return jsonify({"ok": True})


@app.route("/queue/<clip_id>/top", methods=["POST"])
def queue_move_top(clip_id):
    clip = db.get_clip(CONN, clip_id)
    if clip and clip["status"] == "queue":
        db.update_clip(CONN, clip_id, queue_position=db.queue_end_position(CONN, top=True))
        LOGGER.info(f"{clip_id}: moved to the top of the queue - it posts next")
    return redirect(request.referrer or url_for("queue"))


@app.route("/queue/sort", methods=["POST"])
def queue_sort():
    sort = QUEUE_SORTS.get(request.form.get("by", ""))
    if sort:
        label, sort_key, highest_first = sort
        clips = sorted(db.list_queue(CONN), key=sort_key, reverse=highest_first)
        db.reorder_queue(CONN, [clip["id"] for clip in clips])
        LOGGER.info(f"queue sorted: {label.lower()}")
    return redirect(request.referrer or url_for("queue"))


@app.route("/queue/<clip_id>/post", methods=["POST"])
def queue_post_now(clip_id):
    import poster
    clip = db.get_clip(CONN, clip_id)
    if not clip or clip["status"] != "queue":
        flash("That clip isn't in the queue any more.", "error")
        return redirect(url_for("queue"))
    if not poster.enabled_platforms(CFG):
        flash("No platforms are switched on - turn one on under Settings -> Posting first.", "error")
        return redirect(url_for("queue"))
    title = clip.get("title") or clip["original_filename"]
    LOGGER.info(f"{clip_id}: post now requested from the Queue page")
    # force=True: an explicit click posts even if scheduled posting is switched off
    _in_background(lambda: pipeline.run_post(CFG, CONN, force=True, clip_id=clip_id), label="post now")
    if CFG["posting"].get("dry_run", True):
        flash(f"Dry run for '{title}': nothing is uploaded - check Recent Activity on the dashboard for "
              "what would have been posted. The clip goes back to Review.", "success")
    else:
        flash(f"Posting '{title}' now. It moves to Posted when done - watch the dashboard for progress.", "success")
    return redirect(url_for("queue"))


@app.route("/rejected")
def rejected():
    clips = db.list_by_status(CONN, "rejected")
    return render_template("rejected.html", clips=clips, counts=counts_full())


@app.route("/rejected/<clip_id>/restore", methods=["POST"])
def rejected_restore(clip_id):
    db.update_clip(CONN, clip_id, status="review", reject_reason=None)
    LOGGER.info(f"{clip_id}: restored to review")
    return redirect(url_for("rejected"))


@app.route("/posted")
def posted():
    clips = db.list_by_status(CONN, "posted", order="posted_at DESC")
    for clip in clips:
        clip["platforms"] = db.platforms(clip)
    return render_template("posted.html", clips=clips, counts=counts_full())


def _error_location(clip):
    """(label, url) of the tab where an errored clip can be fixed."""
    if clip["status"] == "queue":
        return "Queue", url_for("queue")
    if db.review_ready(clip):
        return "Review", url_for("review")
    return "In Pipeline", url_for("in_pipeline")


@app.route("/errors")
def errors():
    clips = db.open_errors(CONN)
    for clip in clips:
        clip["where"], clip["where_url"] = _error_location(clip)
    return render_template("errors.html", clips=clips, counts=counts_full())


def _log_open_errors():
    """Writes every outstanding error into the activity log at startup. Each one was
    logged when it happened, but those lines scroll out of Recent Activity."""
    clips = db.open_errors(CONN)
    if not clips:
        return
    LOGGER.warning(f"{len(clips)} clip(s) have an unresolved error (see the Errors page):")
    for clip in clips:
        label = db.ERROR_STAGE_LABELS.get(clip["error_stage"], "Failed")
        LOGGER.error(f"{clip['id']} ({clip['original_filename']}): {label} - {clip['error_message']}")


def _gemini_key_env():
    """The name of the environment variable that holds the Gemini API key."""
    return CFG["gemini"].get("api_key_env") or "GEMINI_API_KEY"


def _gemini_key_missing():
    return cfgmod.env_value(_gemini_key_env()) is None


# A context processor's dict is added to every template, so base.html can
# show the missing-key banner on every page.
@app.context_processor
def _inject_setup_state():
    return {"gemini_key_missing": _gemini_key_missing(), "stage_labels": db.ERROR_STAGE_LABELS}


@app.before_request
def _first_run_setup():
    """Until a Gemini key is configured, opening any dashboard page lands on the
    setup page instead - nothing past stage 1 can work without one. 'Skip for now'
    stops the redirect for this browser session (a banner stays up as a reminder).
    """
    if request.method != "GET" or request.path.startswith(("/api/", "/static/", "/media/")):
        return None
    if request.endpoint == "setup" or session.get("setup_skipped"):
        return None
    if _gemini_key_missing():
        return redirect(url_for("setup"))
    return None


def _reanalyze_failed_clips():
    """Re-runs analysis (then caption generation) for every clip whose analysis
    failed - used after a key is saved, since those failures were almost
    certainly caused by the missing/bad key. Stage 2 only picks up freshly
    converted clips, so without this they'd sit flagged until re-analyzed by hand.
    """
    import stage2_analyze
    import stage3_metadata
    review_clips = db.list_by_status(CONN, "review", order="created_at ASC")
    failed = [clip["id"] for clip in review_clips if clip.get("error_stage") == "analyze"]
    if not failed:
        return
    LOGGER.info(f"re-analyzing {len(failed)} clip(s) that failed analysis before the key was set")
    for clip_number, clip_id in enumerate(failed, 1):
        activity.step(f"re-analyzing clip {clip_number} of {len(failed)}")
        stage2_analyze.reanalyze_clip(CFG, CONN, clip_id)
    stage3_metadata.run(CFG, CONN)


@app.route("/setup", methods=["GET"])
def setup():
    current_key = cfgmod.env_value(_gemini_key_env())
    # Show only the last 4 characters, so the key itself never appears on screen.
    current_hint = f"…{current_key[-4:]}" if current_key else None
    return render_template("setup.html", counts=counts_full(), key_env=_gemini_key_env(),
                            current_hint=current_hint)


@app.route("/setup", methods=["POST"])
def setup_save():
    import stage2_analyze

    if request.form.get("action") == "skip":
        session["setup_skipped"] = True
        return redirect(url_for("dashboard"))

    # Also strip quotes, in case the key was pasted as "abc123".
    key = (request.form.get("api_key") or "").strip().strip('"').strip("'")
    if not key:
        flash("Paste your Gemini API key first.", "error")
        return redirect(url_for("setup"))
    if re.search(r"\s|#", key):  # any whitespace character, or a "#"
        flash("That doesn't look like an API key - it contains spaces or a '#'. "
              "Copy just the key itself from Google AI Studio.", "error")
        return redirect(url_for("setup"))

    # ok is True (accepted), False (rejected) or None (couldn't check), so
    # "is False" is used to tell rejected apart from couldn't-check.
    ok, detail = stage2_analyze.check_api_key(key)
    if ok is False:
        flash(f"Google rejected that key, so it wasn't saved: {detail}", "error")
        return redirect(url_for("setup"))

    try:
        cfgmod.save_env_var(_gemini_key_env(), key)
    except OSError as error:
        flash(f"Couldn't write {cfgmod.ENV_PATH}: {error}", "error")
        return redirect(url_for("setup"))
    session.pop("setup_skipped", None)
    LOGGER.info(f"Gemini API key saved to .env via the setup page "
                f"({'verified with Google' if ok else 'could not verify: ' + detail})")

    _in_background(_reanalyze_failed_clips, label="re-analyze after key setup")
    if ok:
        flash("Key verified and saved. Clips that failed analysis are being re-analyzed now - "
              "watch Recent Activity.", "success")
    else:
        flash(f"Key saved, but it couldn't be checked with Google right now ({detail}). "
              "If analysis keeps failing, come back here and re-enter it.", "error")
    return redirect(url_for("dashboard"))


@app.route("/settings", methods=["GET"])
def settings():
    import poster
    try:
        _, raw = cfgmod.load_config_roundtrip()
        config_fields.ensure_defaults(raw)
    except Exception as error:  # noqa: BLE001
        raw = {}
        flash(f"Could not read config.yaml from disk: {error}", "error")
    cfgmod.reload_env()  # so credentials just added to .env show as found
    from poster import tiktok
    tiktok_auth_url = None
    if tiktok.can_connect():
        # Keep one state value per browser session, so the sign-in link stays the
        # same across page reloads and the pasted-back address still matches it.
        session.setdefault("tiktok_state", tiktok.new_state())
        tiktok_auth_url = tiktok.authorize_url(session["tiktok_state"])
    return render_template("settings.html", raw=raw, counts=counts_full(),
                            fields=config_fields.FIELDS, tabs=config_fields.TABS,
                            get=config_fields.get_nested, platforms=poster.setup_status(CFG),
                            discord=_discord_setup(), tiktok_auth_url=tiktok_auth_url)


def _discord_setup():
    """What Settings -> Discord shows: the bot's status and a setup checklist."""
    import importlib.util  # find_spec() checks whether a library is installed without importing it
    import discord_watcher
    discord_settings = CFG.get("discord") or {}
    token = cfgmod.env_value(discord_settings.get("bot_token_env") or "DISCORD_BOT_TOKEN")
    return {
        "status": discord_watcher.status(),
        "token_hint": f"…{token[-4:]}" if token else None,
        "checks": [
            {"label": "discord.py installed", "present": importlib.util.find_spec("discord") is not None,
             "required": True, "note": "run.bat installs it"},
            {"label": "Bot token saved", "present": bool(token), "required": True, "note": ""},
            {"label": "Channel ID set", "present": bool(discord_settings.get("channel_id")), "required": True,
             "note": ""},
            {"label": "yt-dlp installed", "present": importlib.util.find_spec("yt_dlp") is not None,
             "required": False, "note": "only needed to download videos from links"},
        ],
    }


@app.route("/settings/save", methods=["POST"])
def settings_save():
    """Validates the whole Settings form, then saves config.yaml and any
    credentials to .env. Nothing is saved unless every field is valid."""
    global CFG  # this function replaces the module-level CFG with the reloaded config
    from stage2_analyze import validate_model_name

    errors = []
    updates = {}  # path -> parsed value, only committed if everything validates

    for path, field_type, _tab, _default in config_fields.FIELDS:
        if path in config_fields.HIDDEN:
            continue  # not on the page - keep whatever config.yaml has
        if field_type == "bool":
            # an unticked checkbox isn't sent at all, so "present" means ticked
            updates[path] = path in request.form
            continue
        raw_value = request.form.get(path, "")
        try:
            updates[path] = config_fields.coerce(raw_value, field_type)
        except ValueError:
            errors.append(f"'{path}': {raw_value!r} is not a valid number")

    # extra validation beyond basic type parsing, for fields with known real-world constraints
    if not errors:
        try:
            validate_model_name(updates["gemini.model"])
        except RuntimeError as error:
            errors.append(str(error))
        for model in updates["gemini.fallback_models"]:
            try:
                validate_model_name(model)
            except RuntimeError as error:
                errors.append(f"Fallback model: {error}")
        if updates["video.trim_strategy"] not in ("start", "middle"):
            errors.append("Trim strategy must be 'start' or 'middle'")
        if updates["video.overlay_position"] not in ("top-left", "top-right", "bottom-left", "bottom-right"):
            errors.append("Overlay position must be one of the four corners")
        if not (1 <= updates["pipeline.port"] <= 65535):
            errors.append("Server port must be between 1 and 65535")
        if updates["pipeline.run_interval_minutes"] < 1:
            errors.append("Auto-run interval must be at least 1 minute")
        # Hours 0-19 (with or without a leading 0) or 20-23, a colon, then minutes 00-59.
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", updates["posting.daily_time"]):
            errors.append(f"Daily post time {updates['posting.daily_time']!r} must be 24h HH:MM, e.g. '19:00'")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(updates["posting.timezone"])
        except Exception:  # noqa: BLE001
            errors.append(f"'{updates['posting.timezone']}' is not a recognized timezone "
                           "(e.g. 'America/New_York', 'Europe/London', 'UTC')")

    # a Discord bot token pasted into the Discord tab is checked with Discord, then
    # saved to .env (never config.yaml)
    discord_token = (request.form.get("discord_token") or "").strip()
    token_note = None
    if discord_token and not errors:
        import discord_watcher
        if re.search(r"\s", discord_token):
            errors.append("That Discord bot token contains spaces - copy just the token itself.")
        else:
            ok, detail = discord_watcher.check_bot_token(discord_token)
            if ok is False:
                errors.append(detail)
            elif ok is None:
                token_note = f"The Discord token was saved but couldn't be checked right now ({detail})."
            else:
                token_note = f"Discord token saved - it belongs to the bot \"{detail}\"."

    # platform credentials typed into Settings -> Posting -> <platform> (saved to .env)
    credential_updates, credential_errors = _platform_credential_updates()
    errors += credential_errors
    youtube_file, youtube_error = _uploaded_youtube_client_file()
    if youtube_error:
        errors.append(youtube_error)

    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("settings"))

    # The lock stops two Settings saves at once from mixing their changes.
    with _config_write_lock:
        try:
            if os.path.exists(cfgmod.CONFIG_PATH):
                with open(cfgmod.CONFIG_PATH, "r", encoding="utf-8") as config_file:
                    backup = config_file.read()
                with open(cfgmod.CONFIG_PATH + ".bak", "w", encoding="utf-8", newline="") as backup_file:
                    backup_file.write(backup)
        except Exception:  # noqa: BLE001
            pass  # backup is best-effort, don't block the real save over it

        try:
            yaml_rt, data = cfgmod.load_config_roundtrip()
            for path, value in updates.items():
                config_fields.set_nested(data, path, value)
            cfgmod.save_config_roundtrip(yaml_rt, data)
            # Remember the old values so we can tell afterwards what changed.
            old_schedule = _schedule_settings(CFG)
            old_discord_settings = CFG.get("discord") or {}
            old_discord = {setting: old_discord_settings.get(setting) for setting in ("enabled", "channel_id")}
            CFG = cfgmod.load_config()
            if discord_token:
                cfgmod.save_env_var(CFG["discord"].get("bot_token_env") or "DISCORD_BOT_TOKEN", discord_token)
            for var, value in credential_updates.items():
                cfgmod.save_env_var(var, value)
            if youtube_file is not None:
                _save_youtube_client_file(youtube_file)
        except Exception as error:  # noqa: BLE001
            flash(f"Failed to save or reload config.yaml: {error}", "error")
            return redirect(url_for("settings"))

    LOGGER.info("config.yaml updated via the dashboard Settings page")
    # only reschedule on an actual change - rescheduling restarts the interval countdown
    if SCHEDULER is not None and _schedule_settings(CFG) != old_schedule:
        try:
            _schedule_jobs()
        except Exception as error:  # noqa: BLE001
            flash(f"Settings saved, but the schedule couldn't be updated ({error}) - restart Clip Forge "
                  "to apply the new interval/post time.", "error")
    if token_note:
        flash(token_note, "success")
    _apply_discord_change(old_discord, token_changed=bool(discord_token))
    flash("Saved and reloaded. Everything applies immediately, including the schedule, "
          "except paths and server host/port, which need a restart.", "success")
    return redirect(url_for("settings"))


def _platform_credential_updates():
    """Credential boxes from the platform pages -> ({env var: value}, [errors]).
    A blank secret box means "keep what's saved"; plain values (IDs, addresses)
    are saved whenever they change, including being cleared."""
    import poster
    allowed = poster.credential_vars()
    updates, errors = {}, []
    for key in request.form:
        # Credential inputs are named "cred__<ENV VAR NAME>", e.g. "cred__META_PAGE_ID".
        if not key.startswith("cred__"):
            continue
        var = key[len("cred__"):]
        if var not in allowed:
            continue  # only the platform pages' own values can be written
        # a value can appear on two pages (Meta's Page token): use the first one filled in
        filled_in_values = [box.strip() for box in request.form.getlist(key) if box.strip()]
        value = filled_in_values[0] if filled_in_values else ""
        secret = allowed[var]
        current = (os.environ.get(var) or "").strip()
        if secret and not value:
            continue
        if value == current:
            continue
        if re.search(r"\s", value):
            errors.append(f"{var.replace('_', ' ').title()}: that value contains spaces - paste just the value itself.")
            continue
        updates[var] = value
    return updates, errors


def _uploaded_youtube_client_file():
    """The YouTube OAuth client JSON from the file picker -> (bytes or None, error or None)."""
    uploaded_file = request.files.get("youtube_client_secret")
    if not uploaded_file or not uploaded_file.filename:
        return None, None
    data = uploaded_file.read()
    try:
        parsed = json.loads(data)
    except ValueError:
        return None, "That YouTube file isn't the JSON file downloaded from Google Cloud."
    if "web" in parsed and "installed" not in parsed:
        return None, ("That YouTube client file is for a 'Web application'. Create an OAuth client of type "
                      "'Desktop app' instead and upload that file.")
    if "installed" not in parsed:
        return None, "That doesn't look like a Google OAuth client file (no 'installed' section)."
    return data, None


def _save_youtube_client_file(data):
    from poster import youtube
    with open(youtube.CLIENT_SECRET_FILE, "wb") as out:
        out.write(data)
    # a sign-in made with a different client won't work with this one
    if os.path.exists(youtube.TOKEN_FILE):
        os.remove(youtube.TOKEN_FILE)
    LOGGER.info("YouTube OAuth client file uploaded via Settings")


@app.route("/settings/youtube/connect", methods=["POST"])
def settings_youtube_connect():
    from poster import youtube

    def _connect():
        try:
            youtube.connect()
            LOGGER.info("YouTube channel connected")
        except Exception as error:  # noqa: BLE001
            LOGGER.error(f"YouTube connect failed - {error}")
    # The sign-in waits for the user in a browser, so it runs on its own thread.
    threading.Thread(target=_connect, daemon=True, name="youtube-connect").start()
    flash("A Google sign-in window is opening on this PC. Sign in to your channel and allow access, "
          "then reload this page - it should say Channel connected.", "success")
    return redirect(url_for("settings") + "#posting/youtube")


@app.route("/settings/youtube/disconnect", methods=["POST"])
def settings_youtube_disconnect():
    from poster import youtube
    if os.path.exists(youtube.TOKEN_FILE):
        os.remove(youtube.TOKEN_FILE)
    LOGGER.info("YouTube channel disconnected via Settings")
    flash("YouTube disconnected. Connect again before the next post.", "success")
    return redirect(url_for("settings") + "#posting/youtube")


@app.route("/settings/tiktok/connect", methods=["POST"])
def settings_tiktok_connect():
    from poster import tiktok
    try:
        tiktok.finish_connect(request.form.get("tiktok_redirect_result"), session.get("tiktok_state"))
    except Exception as error:  # noqa: BLE001
        flash(f"Couldn't connect TikTok: {error}", "error")
    else:  # runs only if no exception was raised
        session.pop("tiktok_state", None)
        LOGGER.info("TikTok connected via Settings")
        flash("TikTok connected - Clip Forge will renew the sign-in automatically before each post.", "success")
    return redirect(url_for("settings") + "#posting/tiktok")


def _apply_discord_change(old, token_changed):
    """Starts the Discord watcher as soon as it's set up, without a restart. A bot
    that's already connected can't switch token/channel or stop on the fly, so
    those changes ask for a restart."""
    import discord_watcher
    discord_settings = CFG.get("discord") or {}
    changed = token_changed or discord_settings.get("channel_id") != old.get("channel_id")
    if discord_settings.get("enabled"):
        if not discord_watcher.is_running():
            discord_watcher.start_discord_watcher(CFG)
        elif changed:
            flash("The Discord bot is already connected - restart Clip Forge to switch it to the new "
                  "token/channel.", "error")
    elif discord_watcher.is_running():
        flash("Discord import is now off - restart Clip Forge to disconnect the bot.", "error")
    else:
        discord_watcher.start_discord_watcher(CFG)  # just records the "off" status


# send_from_directory() only serves files inside the given folder, so a crafted
# address can't reach files elsewhere on the computer.
@app.route("/media/converted/<path:filename>")
def media_converted(filename):
    return send_from_directory(CFG["paths"]["converted"], filename)


@app.route("/media/thumb/<path:filename>")
def media_thumb(filename):
    return send_from_directory(CFG["paths"]["thumbnails"], filename)


if __name__ == "__main__":
    from apscheduler.schedulers.background import BackgroundScheduler
    from discord_watcher import start_discord_watcher

    SCHEDULER = BackgroundScheduler(timezone=CFG["posting"].get("timezone", "UTC"))
    _schedule_jobs()
    SCHEDULER.start()

    start_discord_watcher(CFG)

    LOGGER.info(f"Clip Forge starting on http://{CFG['pipeline']['host']}:{CFG['pipeline']['port']}")
    _log_open_errors()
    app.run(host=CFG["pipeline"]["host"], port=CFG["pipeline"]["port"], debug=False,
            use_reloader=False, threaded=True)
