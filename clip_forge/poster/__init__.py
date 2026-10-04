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

_HERE = os.path.dirname(os.path.abspath(__file__))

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
    out = {}
    for spec in PLATFORM_SETUP.values():
        values = list(spec.get("fields", []))
        for _title, choice in (spec.get("options") or {}).get("choices", []):
            values += choice
        for var, _label, secret, _required in values:
            out[var] = out.get(var, False) or secret
    return out


def _value_status(var, label, secret, required):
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
    out = []
    for pid, spec in PLATFORM_SETUP.items():
        values = [_value_status(*v) for v in spec.get("fields", [])]
        files = [{"name": f"poster/{fname}", "note": note, "required": required,
                  "present": os.path.exists(os.path.join(_HERE, fname))}
                 for fname, note, required in spec.get("files", [])]
        options = None
        options_ok = True
        if spec.get("options"):
            choices = []
            for title, choice in spec["options"]["choices"]:
                vals = [_value_status(*v) for v in choice]
                choices.append({"title": title, "fields": vals,
                                "complete": all(v["present"] for v in vals if v["required"])})
            options = {"title": spec["options"]["title"], "choices": choices}
            options_ok = any(c["complete"] for c in choices)
        ready = (all(v["present"] for v in values if v["required"])
                 and all(f["present"] for f in files if f["required"]) and options_ok)
        out.append({"id": pid, "label": spec["label"],
                    "enabled": bool((accounts.get(pid) or {}).get("enabled")),
                    "ready": ready, "fields": values, "files": files, "options": options})
    return out


PLATFORM_MODULES = {
    "youtube": "poster.youtube",
    "facebook": "poster.facebook_instagram",
    "instagram": "poster.facebook_instagram",
    "twitter": "poster.twitter",
    "tiktok": "poster.tiktok",
}


def enabled_platforms(cfg):
    return [name for name, acc in cfg["posting"]["accounts"].items() if acc.get("enabled")]


def post_clip(cfg, conn, clip):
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
        db.update_clip(conn, clip["id"], status="review",
                        platforms_json=json.dumps({n: {"ok": True, "info": "dry_run"} for n in platforms}))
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
            mod = importlib.import_module(module_path)
            ok, info = mod.post(cfg, clip, platform=name)
            results[name] = {"ok": ok, "info": info}
            any_ok = any_ok or ok
            level = logger.info if ok else logger.error
            level(f"{name}: {'posted' if ok else 'FAILED'} - {info}")
        except Exception as e:  # noqa: BLE001
            results[name] = {"ok": False, "info": str(e)}
            logger.error(f"{name}: exception - {e}")

    if any_ok:
        db.update_clip(conn, clip["id"], status="posted", posted_at=db.now(),
                        platforms_json=json.dumps(results), error_message=None, error_stage=None)
    else:
        # back to Review flagged "Posting failed", so the queue moves on to the next
        # clip instead of retrying this one every day, and it can be re-approved
        # once the platform problem is fixed
        failures = "; ".join(f"{name}: {r['info']}" for name, r in results.items())
        db.update_clip(conn, clip["id"], status="review", platforms_json=json.dumps(results),
                        error_message=f"every platform failed - {failures}", error_stage="post")
        logger.error(f"{clip['id']}: posting failed on every platform - moved back to Review")
    return any_ok
