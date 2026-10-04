"""Stage 2: send each converted clip to Gemini for content analysis:
 - quality/action score 0-10
 - copyrighted music detection
 - risky/NSFW voice-chat or swearing detection
 - a short factual description (fed into stage 3 for metadata generation)
Auto-rejects clips that fail the configured thresholds.
"""
import os
import json
import time
import re
import datetime
import threading

import activity
import config as cfgmod
import db
from logger import get_logger

ANALYSIS_PROMPT = """You are reviewing a short vertical gameplay clip before it is posted to social media.
Watch the video and respond with ONLY a JSON object (no markdown fences, no extra text) with this exact shape:

{
  "game": "<the specific video game being played, e.g. 'Rust', 'Counter-Strike 2', 'Fortnite', 'Valorant', 'Minecraft' - your best guess from the HUD, UI, weapons, character models, and gameplay shown. Use an empty string only if you genuinely cannot tell.>",
  "score": <integer 0-10, how entertaining/postable the clip is - action, a funny moment, a clean kill, a satisfying build, etc>,
  "music_detected": <true/false - is there recognizable copyrighted background music (radio, licensed song) playing>,
  "voice_risky": <true/false - does any voice chat contain swearing, slurs, or brand-unsafe language>,
  "dark_footage": <true/false - is the footage too dark/hard to see>,
  "description": "<one or two factual sentences describing what happens in the clip, in third person, no opinions>"
}

Score guidance: 0-3 boring/nothing happens, 4-6 mildly interesting, 7-8 solid clip, 9-10 exceptional/highlight-reel worthy.
"""


def _looks_like_a_raw_key_not_a_var_name(s):
    # Environment variable names are conventionally UPPER_SNAKE_CASE (letters, digits,
    # underscore, starting with a letter). If it contains lowercase letters, dots, or
    # dashes, it's almost certainly an actual API key value pasted where a variable
    # *name* belongs.
    return not re.fullmatch(r"[A-Z][A-Z0-9_]*", s or "")


def _client(cfg):
    from google import genai
    from google.genai import types
    env_var_name = cfg["gemini"]["api_key_env"]

    if _looks_like_a_raw_key_not_a_var_name(env_var_name):
        raise RuntimeError(
            f"config.yaml's gemini.api_key_env is set to '{env_var_name}', which looks like an "
            "actual API key rather than an environment variable name. Fix config.yaml so "
            "api_key_env is back to \"GEMINI_API_KEY\", and instead put the real key in a .env "
            "file (GEMINI_API_KEY=your-key-here) in the project root, or in a system environment "
            "variable. If that value is a real key, it's now been exposed - regenerate it at "
            "https://aistudio.google.com/apikey."
        )

    api_key = cfgmod.env_value(env_var_name)
    if not api_key:
        raise RuntimeError(
            f"No Gemini API key is set ({env_var_name}). Open the dashboard's Setup page "
            "(/setup) to enter one - it's saved to .env and used straight away, and clips "
            "that failed analysis are re-analyzed automatically."
        )
    timeout_s = cfg["gemini"].get("request_timeout_seconds") or 180
    return genai.Client(api_key=api_key,
                        http_options=types.HttpOptions(timeout=int(timeout_s * 1000)))


def check_api_key(api_key):
    """Makes one cheap call to confirm a key works before it gets saved.
    Returns (True, msg) if Google accepted it, (False, msg) if Google rejected it,
    or (None, msg) if it couldn't be checked (offline, Google having an outage...).
    """
    from google import genai
    from google.genai import errors, types
    try:
        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=20_000))
        next(iter(client.models.list(config={"page_size": 1})), None)
        return True, "key accepted by Google"
    except errors.ClientError as e:
        # an invalid key comes back as 400 INVALID_ARGUMENT ("API key not valid"),
        # a disabled/restricted one as 401/403
        if e.code in (400, 401, 403):
            return False, getattr(e, "message", None) or str(e)
        return None, str(e)
    except Exception as e:  # noqa: BLE001
        return None, str(e)


_MODEL_NAME_RE = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")


def validate_model_name(model):
    """Fail fast with a clear, self-diagnosing message if the configured model
    string isn't a plausible Gemini model id - e.g. it has whitespace, a
    'models/' prefix, uppercase letters, or other stray characters that would
    otherwise only surface as a cryptic 'unexpected model name format' from
    the API itself.
    """
    if not model or not _MODEL_NAME_RE.fullmatch(model):
        raise RuntimeError(
            f"config.yaml's gemini.model is set to {model!r}, which doesn't look like a "
            "valid Gemini model id (expected something like 'gemini-3.6-flash' - lowercase "
            "letters, digits, dots and dashes only, no 'models/' prefix, no quotes, spaces, "
            "or newlines). Open config.yaml, fix the gemini.model value, save it, and "
            "restart Clip Forge."
        )


TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}


def _extract_status_code(e):
    # google-genai errors usually carry the code as an attribute, but we also
    # fall back to sniffing it out of the string repr of the error dict.
    code = getattr(e, "code", None)
    if isinstance(code, int):
        return code
    m = re.search(r"'code':\s*(\d+)", str(e))
    return int(m.group(1)) if m else None


def is_daily_quota_error(e):
    """True for a 429 caused by a model's requests-per-day limit (Google's error
    names the quota, e.g. 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'),
    as opposed to the per-minute limit, which clears on its own within a minute.
    """
    return _extract_status_code(e) == 429 and "PerDay" in str(e)


def is_timeout(e):
    try:
        import httpx
        if isinstance(e, httpx.TimeoutException):
            return True
    except ImportError:
        pass
    return isinstance(e, TimeoutError) or "timed out" in str(e).lower()


def _suggested_retry_delay(e):
    # 429s carry a RetryInfo detail, e.g. 'retryDelay': '37s'
    m = re.search(r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s", str(e))
    return float(m.group(1)) if m else None


def call_with_retry(fn, *, max_retries, backoff_seconds, logger, context):
    """Calls fn() and retries with exponential backoff if it fails with a
    transient error (429/500/502/503/504 - rate limits and temporary server
    overload). A 429 waits at least as long as Google's suggested retry delay.
    Raised immediately, without retrying: non-transient errors (400 bad request,
    401/403 auth, 404...), daily-quota 429s (won't clear until tomorrow) and
    timeouts (retrying the same model just risks another multi-minute wait -
    call_with_model_fallback moves on to the next model instead).
    """
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            code = _extract_status_code(e)
            attempt += 1
            if code in TRANSIENT_HTTP_CODES and attempt <= max_retries \
                    and not is_daily_quota_error(e):
                wait = backoff_seconds * (2 ** (attempt - 1))
                suggested = _suggested_retry_delay(e) if code == 429 else None
                if suggested:
                    wait = min(max(wait, suggested + 1), 120)
                logger.warning(
                    f"{context}: transient error ({code}), retrying in {wait:.0f}s "
                    f"(attempt {attempt}/{max_retries})..."
                )
                time.sleep(wait)
                continue
            raise


def is_transient(e):
    return _extract_status_code(e) in TRANSIENT_HTTP_CODES


class AllModelsOutOfQuota(RuntimeError):
    """Every configured model has used up its requests for the day."""


# model -> when its daily quota resets. In memory only: after a restart, the
# first call to a still-exhausted model just gets the same 429 and re-marks it.
_out_of_quota_until = {}
_quota_lock = threading.Lock()


def _next_quota_reset():
    # Gemini API per-day limits reset at midnight Pacific time
    try:
        from zoneinfo import ZoneInfo
        pacific = ZoneInfo("America/Los_Angeles")
    except Exception:  # noqa: BLE001 - no tz database available
        pacific = datetime.timezone(datetime.timedelta(hours=-8))
    now = datetime.datetime.now(pacific)
    return (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _format_local(dt):
    return dt.astimezone().strftime("%H:%M")


def mark_out_of_quota(model):
    reset = _next_quota_reset()
    with _quota_lock:
        _out_of_quota_until[model] = reset
    return reset


def models_with_quota(models):
    now = datetime.datetime.now(datetime.timezone.utc)
    with _quota_lock:
        for m, until in list(_out_of_quota_until.items()):
            if until <= now:
                del _out_of_quota_until[m]
        return [m for m in models if m not in _out_of_quota_until]


def out_of_quota_message(models):
    with _quota_lock:
        resets = [_out_of_quota_until[m] for m in models if m in _out_of_quota_until]
    when = f" at {_format_local(min(resets))}" if resets else ""
    return (f"all configured Gemini models ({', '.join(models)}) have used up today's requests - "
            f"waiting for the daily reset{when}, then this is retried automatically")


def call_with_model_fallback(fn_for_model, models, *, max_retries, backoff_seconds, logger, context):
    """Tries each model in `models` (in order) using call_with_retry, moving on
    to the next one when a model:
      - is overloaded or erroring (429/5xx) even after retries - this happens
        for hours at a time on newer models while others are healthy,
      - times out, or
      - has used up its daily request limit - it's then skipped by every call
        until the quota resets, instead of being retried clip after clip.
    Non-transient errors (bad request, auth, etc) are raised immediately, since
    those indicate a config/code problem that no amount of model-hopping will fix.
    Raises AllModelsOutOfQuota when no model has daily quota left.
    """
    usable = models_with_quota(models)
    if not usable:
        raise AllModelsOutOfQuota(out_of_quota_message(models))
    last_err = None
    for i, model in enumerate(usable):
        try:
            return call_with_retry(
                lambda m=model: fn_for_model(m),
                max_retries=max_retries, backoff_seconds=backoff_seconds,
                logger=logger, context=f"{context} (model={model})",
            )
        except Exception as e:  # noqa: BLE001
            last_err = e
            if is_daily_quota_error(e):
                reset = mark_out_of_quota(model)
                logger.warning(f"{context}: model '{model}' has used up its daily request limit - "
                               f"skipping it until the quota resets at {_format_local(reset)}")
                reason = "out of daily quota"
            elif is_timeout(e):
                reason = "timed out"
            elif is_transient(e):
                reason = "still failing after retries"
            else:
                raise
            if i == len(usable) - 1:
                if not models_with_quota(models):
                    raise AllModelsOutOfQuota(out_of_quota_message(models)) from e
                raise
            logger.warning(f"{context}: model '{model}' {reason}, "
                           f"falling back to next configured model '{usable[i + 1]}'...")
    raise last_err


def analyze_clip(cfg, client, video_path, logger=None):
    gcfg = cfg["gemini"]
    models = [gcfg["model"]] + list(gcfg.get("fallback_models") or [])
    for m in models:
        validate_model_name(m)
    max_retries = gcfg.get("max_retries", 3)
    backoff = gcfg.get("retry_backoff_seconds", 5)
    logger = logger or get_logger(cfg, "clip_forge.stage2")
    if not models_with_quota(models):
        raise AllModelsOutOfQuota(out_of_quota_message(models))  # don't bother uploading

    uploaded = call_with_retry(
        lambda: client.files.upload(file=video_path),
        max_retries=max_retries, backoff_seconds=backoff, logger=logger, context="file upload",
    )
    # wait for the file to finish processing on Google's side, but not forever -
    # a file stuck in PROCESSING would otherwise hang the whole pipeline run
    timeout_s = gcfg.get("request_timeout_seconds") or 180
    deadline = time.monotonic() + timeout_s
    while uploaded.state.name == "PROCESSING":
        if time.monotonic() > deadline:
            raise RuntimeError(f"Gemini was still processing the uploaded video after {timeout_s}s "
                               "(gemini.request_timeout_seconds) - try Re-analyze later")
        time.sleep(2)
        uploaded = client.files.get(name=uploaded.name)
    if uploaded.state.name == "FAILED":
        raise RuntimeError("Gemini file upload failed")

    try:
        resp = call_with_model_fallback(
            lambda m: client.models.generate_content(model=m, contents=[uploaded, ANALYSIS_PROMPT]),
            models, max_retries=max_retries, backoff_seconds=backoff,
            logger=logger, context="generate_content",
        )
    except AllModelsOutOfQuota:
        raise
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Gemini generate_content failed for model(s) {models!r}: {e}") from e

    text = resp.text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[1] if "\n" in text else text
        if text.lower().startswith("json"):
            text = text[4:]
    return json.loads(text)


def _analyze_and_store(cfg, conn, client, clip, logger):
    """Runs Gemini analysis for one clip and writes the outcome to the DB.
    Used both by the automatic pipeline run() and the manual "Re-analyze" button.

    On success: stores score/flags/description, clears any prior analysis error,
    and moves the clip to 'review' or 'rejected' based on the configured thresholds.

    On failure: the clip stays visible with status='review' and error_stage='analyze',
    so it shows up on the In Pipeline tab (with its already-converted video playable)
    flagged as "Analysis failed: ..." instead of disappearing. From there it can be
    manually re-analyzed.
    """
    clip_id = clip["id"]
    gcfg = cfg["gemini"]
    try:
        usable = models_with_quota([gcfg["model"]] + list(gcfg.get("fallback_models") or []))
        if usable:
            logger.info(f"{clip_id}: uploading to Gemini (model={usable[0]!r})...")
        result = analyze_clip(cfg, client, clip["converted_path"], logger=logger)

        score = int(result.get("score", 0))
        music = bool(result.get("music_detected", False))
        voice = bool(result.get("voice_risky", False))
        dark = bool(result.get("dark_footage", False))
        desc = result.get("description", "")
        game = (result.get("game") or "").strip()

        flags = {"music": music, "voice": voice, "dark_footage": dark}
        logger.info(f"{clip_id}: score {score}/10, game={game!r}, flags music={music} voice={voice} dark={dark}")

        reasons = []
        if score < gcfg["reject_below_score"]:
            reasons.append(f"low quality score ({score}/10)")
        if music and gcfg["reject_on_music"]:
            reasons.append("music detected (copyright risk)")
        if voice and gcfg["reject_on_risky_voice"]:
            reasons.append("voice chat flagged as risky for the brand")

        # only clear an analysis error - a failed post or caption generation
        # still needs attention even if the clip re-analyzes fine
        error_fields = {"error_message": None, "error_stage": None} \
            if clip.get("error_stage") in ("analyze", "quota") else {}
        db.update_clip(conn, clip_id, score=score, flags_json=json.dumps(flags),
                        description=desc, game=game, **error_fields)

        if reasons:
            reason = "; ".join(reasons)
            db.update_clip(conn, clip_id, status="rejected", reject_reason=reason)
            logger.warning(f"REJECTED {clip_id}: {reason}")
        else:
            db.update_clip(conn, clip_id, status="review", reject_reason=None)
        return True
    except AllModelsOutOfQuota as e:
        # not the clip's fault - park it as "waiting for quota" (In Pipeline) and let
        # run() pick it up again once a model has requests left
        db.update_clip(conn, clip_id, status="review", error_message=str(e), error_stage="quota")
        logger.warning(f"{clip_id}: analysis postponed - {e}")
        return False
    except Exception as e:  # noqa: BLE001
        _mark_analyze_failed(conn, clip_id, str(e))
        logger.error(f"{clip_id}: analysis failed - {e}")
        return False


def _mark_analyze_failed(conn, clip_id, err):
    db.update_clip(conn, clip_id, status="review", error_message=err, error_stage="analyze")


def reanalyze_clip(cfg, conn, clip_id):
    """Manually re-run analysis for one specific clip - used by the dashboard's
    "Re-analyze" button on clips flagged with a prior analysis failure (or on
    any clip, if you just want a second opinion).
    """
    logger = get_logger(cfg, "clip_forge.stage2")
    clip = db.get_clip(conn, clip_id)
    if not clip:
        logger.error(f"reanalyze requested for unknown clip id '{clip_id}'")
        return False
    if not clip.get("converted_path") or not os.path.exists(clip["converted_path"]):
        msg = f"converted video not found at '{clip.get('converted_path')}' - try Reconvert first"
        logger.error(f"{clip_id}: {msg}")
        # flagged as a conversion problem, so stage 1 also retries it automatically
        db.update_clip(conn, clip_id, status="review", error_message=msg, error_stage="convert")
        return False

    try:
        client = _client(cfg)
    except Exception as e:  # noqa: BLE001
        _mark_analyze_failed(conn, clip_id, str(e))
        logger.error(f"{clip_id}: re-analysis failed - {e}")
        return False

    logger.info(f"{clip_id}: re-analyzing (manual)...")
    return _analyze_and_store(cfg, conn, client, clip, logger)


def run(cfg, conn):
    logger = get_logger(cfg, "clip_forge.stage2")
    pending = db.list_by_status(conn, "converted", order="created_at ASC")
    gcfg = cfg["gemini"]
    if models_with_quota([gcfg["model"]] + list(gcfg.get("fallback_models") or [])):
        # clips postponed earlier because every model was out of daily quota
        pending += [c for c in db.list_by_status(conn, "review", order="created_at ASC")
                    if c.get("error_stage") == "quota"]
    if not pending:
        return 0

    logger.info(f"analyzing {len(pending)} clip(s)")
    client = None
    processed = 0

    for n, clip in enumerate(pending, 1):
        clip_id = clip["id"]
        activity.step(f"analyzing clip {n} of {len(pending)}")
        if client is None:
            try:
                client = _client(cfg)
            except Exception as e:  # noqa: BLE001
                _mark_analyze_failed(conn, clip_id, str(e))
                logger.error(f"{clip_id}: analysis failed - {e}")
                continue
        if _analyze_and_store(cfg, conn, client, clip, logger):
            processed += 1

    return processed
