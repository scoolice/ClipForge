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
import json
import importlib

import db
from logger import get_logger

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

    logger.info(f"posting to {len(platforms)} account(s): {', '.join(platforms)}")
    results = {}
    any_ok = False
    dry_run = cfg["posting"].get("dry_run", True)

    for name in platforms:
        module_path = PLATFORM_MODULES.get(name)
        if not module_path:
            results[name] = {"ok": False, "info": "unknown platform"}
            continue
        try:
            if dry_run:
                logger.info(f"[DRY RUN] would post '{clip['title']}' to {name}")
                results[name] = {"ok": True, "info": "dry_run"}
                any_ok = True
                continue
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
