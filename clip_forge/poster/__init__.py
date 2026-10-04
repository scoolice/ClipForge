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

# What each platform needs before it can post. Shown as a checklist on its
# Settings -> Posting page (values are never shown, only whether they're set).
PLATFORM_SETUP = {
    "youtube": {"label": "YouTube", "env": [], "files": [
        ("youtube_client_secret.json", "OAuth client file downloaded from Google Cloud", True),
        ("youtube_token.json", "saved sign-in - created the first time it posts", False),
    ]},
    "facebook": {"label": "Facebook", "files": [],
                 "env": ["META_PAGE_ID", "META_PAGE_ACCESS_TOKEN"]},
    "instagram": {"label": "Instagram", "files": [],
                  "env": ["META_IG_USER_ID", "META_PAGE_ACCESS_TOKEN", "META_PUBLIC_VIDEO_URL_BASE"]},
    "tiktok": {"label": "TikTok", "files": [], "env": ["TIKTOK_ACCESS_TOKEN"]},
    "twitter": {"label": "Twitter / X", "files": [],
                "env": ["TWITTER_API_KEY", "TWITTER_API_SECRET", "TWITTER_ACCESS_TOKEN", "TWITTER_ACCESS_SECRET"]},
}


def setup_status(cfg):
    """[{id, label, enabled, ready, checks: [{name, kind, note, required, present}]}]
    for every platform, in display order."""
    accounts = cfg["posting"].get("accounts") or {}
    out = []
    for pid, spec in PLATFORM_SETUP.items():
        checks = [{"name": var, "kind": "env", "note": "", "required": True,
                   "present": bool((os.environ.get(var) or "").strip())} for var in spec["env"]]
        checks += [{"name": f"poster/{fname}", "kind": "file", "note": note, "required": required,
                    "present": os.path.exists(os.path.join(_HERE, fname))}
                   for fname, note, required in spec["files"]]
        out.append({"id": pid, "label": spec["label"],
                    "enabled": bool((accounts.get(pid) or {}).get("enabled")),
                    "ready": all(c["present"] for c in checks if c["required"]),
                    "checks": checks})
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
