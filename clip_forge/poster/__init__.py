"""Posting layer. Each platform module exposes post(cfg, clip) -> (ok: bool, info: str).

IMPORTANT REAL-WORLD LIMITS (not a bug in this code, these are the platforms' rules):
- YouTube: needs a one-time OAuth consent in a browser (see youtube.py) then works fully automated.
- Twitter/X: needs Elevated/paid API access for video upload; free tier is read-mostly.
- Facebook/Instagram: Graph API video publishing needs a video hosted at a public URL, OR
  chunked resumable upload to Meta's upload host - this app uses the resumable upload method,
  but Instagram Reels publishing still requires a Business/Creator IG account linked to a FB Page
  and a long-lived Page access token.
- TikTok: the Content Posting API requires your app to pass TikTok's audit before you can publish
  directly to a public account. Until audited, posts land in the creator's TikTok inbox as drafts.

Keep config.posting.dry_run: true until you've configured and smoke-tested each platform you enable.
"""
import os
import json
import importlib

import activity
import db
from logger import get_logger

_HERE = os.path.dirname(os.path.abspath(__file__))  # the poster/ folder

# What each platform needs before it can post, driving its Settings -> Posting
# page: one input box per value (saved to .env), a checklist, and whether it's
# ready. Fields: (env var, label, secret, required). Secret values are never
# shown back - only their last 4 characters. "options" are alternative setups,
# any one of which is enough (e.g. TikTok's auto-renewing sign-in vs a raw token).
PLATFORM_SETUP = {
    "youtube": {"label": "YouTube", "fields": [], "files": [
        ("youtube_client_secret.json", "OAuth client file downloaded from Google Cloud", True),
        ("youtube_token.json", "your saved sign-in - created when you connect your channel", False),
    ]},
    "facebook": {"label": "Facebook", "fields": [
        ("META_PAGE_ID", "Page ID", False, True),
        ("META_PAGE_ACCESS_TOKEN", "Page access token", True, True),
    ]},
    "instagram": {"label": "Instagram", "fields": [
        ("META_IG_USER_ID", "Instagram account ID", False, True),
        ("META_PAGE_ACCESS_TOKEN", "Page access token (same one as Facebook)", True, True),
    ], "options": {"title": "Video hosting - where Instagram downloads the video from", "choices": [
        ("Storage bucket (recommended)", [
            ("IG_STORAGE_BUCKET", "Bucket name", False, True),
            ("IG_STORAGE_ACCESS_KEY_ID", "Access key ID", True, True),
            ("IG_STORAGE_SECRET_ACCESS_KEY", "Secret access key", True, True),
            ("IG_STORAGE_ENDPOINT", "Endpoint URL (Cloudflare R2 and other non-Amazon providers)", False, False),
            ("IG_STORAGE_REGION", "Region (Amazon S3 only, e.g. us-east-1)", False, False),
        ]),
        ("Your own public web folder", [
            ("META_PUBLIC_VIDEO_URL_BASE", "Public address of a folder the converted clips are synced to", False, True),
        ]),
    ]}},
    "tiktok": {"label": "TikTok", "fields": [], "options": {"title": "Sign-in", "choices": [
        ("Auto-renewing sign-in (recommended)", [
            ("TIKTOK_CLIENT_KEY", "Client key", False, True),
            ("TIKTOK_CLIENT_SECRET", "Client secret", True, True),
            ("TIKTOK_REDIRECT_URI", "Redirect URI (exactly as registered in your TikTok app)", False, False),
            ("TIKTOK_REFRESH_TOKEN", "Refresh token - filled in by Connect TikTok below", True, True),
        ]),
        ("Access token only (stops working after 24 hours)", [
            ("TIKTOK_ACCESS_TOKEN", "Access token", True, True),
        ]),
    ]}},
    "twitter": {"label": "Twitter / X", "fields": [
        ("TWITTER_API_KEY", "API key", True, True),
        ("TWITTER_API_SECRET", "API key secret", True, True),
        ("TWITTER_ACCESS_TOKEN", "Access token", True, True),
        ("TWITTER_ACCESS_SECRET", "Access token secret", True, True),
    ]},
}


def credential_vars():
    """Every env var the platform pages are allowed to write, -> whether it's secret."""
    is_secret_by_var = {}
    for spec in PLATFORM_SETUP.values():
        all_fields = list(spec.get("fields", []))
        for _title, choice_fields in (spec.get("options") or {}).get("choices", []):
            all_fields += choice_fields
        for var, _label, secret, _required in all_fields:
            # A var listed by two platforms counts as secret if either says so.
            is_secret_by_var[var] = is_secret_by_var.get(var, False) or secret
    return is_secret_by_var


def _value_status(var, label, secret, required):
    """What the Settings page shows for one credential: whether it's set and,
    for secrets, only the last 4 characters."""
    value = (os.environ.get(var) or "").strip()
    if not value:
        shown = ""
    elif secret:
        shown = f"…{value[-4:]}"
    else:
        shown = value
    return {"name": var, "label": label, "secret": secret, "required": required,
            "present": bool(value), "shown": shown}


def setup_status(cfg):
    """[{id, label, enabled, ready, fields, options, files}] for every platform,
    in display order. Never includes secret values - only their last 4 chars."""
    accounts = cfg["posting"].get("accounts") or {}
    statuses = []
    for platform_id, spec in PLATFORM_SETUP.items():
        # *field unpacks the (var, label, secret, required) tuple into four arguments.
        field_statuses = [_value_status(*field) for field in spec.get("fields", [])]

        files = []
        for filename, note, required in spec.get("files", []):
            files.append({"name": f"poster/{filename}", "note": note, "required": required,
                          "present": os.path.exists(os.path.join(_HERE, filename))})

        options = None
        has_complete_option = True  # platforms without alternative setups don't need one
        if spec.get("options"):
            choices = []
            for title, choice_fields in spec["options"]["choices"]:
                choice_statuses = [_value_status(*field) for field in choice_fields]
                is_complete = all(status["present"] for status in choice_statuses if status["required"])
                choices.append({"title": title, "fields": choice_statuses, "complete": is_complete})
            options = {"title": spec["options"]["title"], "choices": choices}
            has_complete_option = any(choice["complete"] for choice in choices)

        has_required_fields = all(status["present"] for status in field_statuses if status["required"])
        has_required_files = all(file_status["present"] for file_status in files if file_status["required"])
        ready = has_required_fields and has_required_files and has_complete_option

        statuses.append({"id": platform_id, "label": spec["label"],
                         "enabled": bool((accounts.get(platform_id) or {}).get("enabled")),
                         "ready": ready, "fields": field_statuses, "files": files, "options": options})
    return statuses


PLATFORM_MODULES = {
    "youtube": "poster.youtube",
    "facebook": "poster.facebook_instagram",
    "instagram": "poster.facebook_instagram",
    "twitter": "poster.twitter",
    "tiktok": "poster.tiktok",
}


def enabled_platforms(cfg):
    return [name for name, account in cfg["posting"]["accounts"].items() if account.get("enabled")]


def post_clip(cfg, conn, clip):
    """Posts one clip to every enabled platform (or just logs it in dry-run
    mode). Returns True if at least one platform accepted it."""
    logger = get_logger(cfg, "clip_forge.poster")
    platforms = enabled_platforms(cfg)
    if not platforms:
        logger.warning("POSTER_ACCOUNTS is blank -- nothing is enabled in config.yaml posting.accounts")
        return False

    if cfg["posting"].get("dry_run", True):
        # a rehearsal: log what would happen, upload nothing, and hand the clip back
        # to Review instead of marking it posted - otherwise every test post would
        # silently use up a real clip
        for name in platforms:
            logger.info(f"[DRY RUN] would post '{clip['title']}' to {name}")
        dry_run_results = {name: {"ok": True, "info": "dry_run"} for name in platforms}
        db.update_clip(conn, clip["id"], status="review", platforms_json=json.dumps(dry_run_results))
        logger.info(f"{clip['id']}: dry run - nothing was uploaded, clip returned to Review")
        return False

    logger.info(f"posting to {len(platforms)} account(s): {', '.join(platforms)}")
    results = {}
    any_ok = False

    for name in platforms:
        activity.step(f"posting to {name}")
        module_path = PLATFORM_MODULES.get(name)
        if not module_path:
            results[name] = {"ok": False, "info": "unknown platform"}
            continue
        try:
            # Load the platform's module by name, e.g. "poster.youtube", only when
            # it's needed - so a missing library for one platform can't break the others.
            platform_module = importlib.import_module(module_path)
            ok, info = platform_module.post(cfg, clip, platform=name)
            results[name] = {"ok": ok, "info": info}
            any_ok = any_ok or ok
            if ok:
                logger.info(f"{name}: posted - {info}")
            else:
                logger.error(f"{name}: FAILED - {info}")
        except Exception as error:  # noqa: BLE001
            results[name] = {"ok": False, "info": str(error)}
            logger.error(f"{name}: exception - {error}")

    if any_ok:
        db.update_clip(conn, clip["id"], status="posted", posted_at=db.now(),
                        platforms_json=json.dumps(results), error_message=None, error_stage=None)
    else:
        # back to Review flagged "Posting failed", so the queue moves on to the next
        # clip instead of retrying this one every day, and it can be re-approved
        # once the platform problem is fixed
        failures = "; ".join(f"{name}: {result['info']}" for name, result in results.items())
        db.update_clip(conn, clip["id"], status="review", platforms_json=json.dumps(results),
                        error_message=f"every platform failed - {failures}", error_stage="post")
        logger.error(f"{clip['id']}: posting failed on every platform - moved back to Review")
    return any_ok
