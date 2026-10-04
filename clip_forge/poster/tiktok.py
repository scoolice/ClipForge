"""TikTok poster (Content Posting API).

Setup (one time):
1. Register an app at developers.tiktok.com and apply for the "Content Posting API" scope
   (video.publish). Until TikTok audits and approves your app for direct posting, uploads
   land as a private draft in the creator's TikTok inbox rather than posting publicly - this
   is a TikTok platform restriction, not something this code can bypass.
2. Complete the OAuth flow to get an access token for the creator's account and set:
     TIKTOK_ACCESS_TOKEN
3. Set posting.accounts.tiktok.enabled: true in config.yaml.
"""
import os
import requests

INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"


def post(cfg, clip, platform="tiktok"):
    token = os.environ.get("TIKTOK_ACCESS_TOKEN")
    if not token:
        return False, "missing TIKTOK_ACCESS_TOKEN environment variable"

    path = clip["converted_path"]
    size = os.path.getsize(path)
    caption = f"{clip.get('title', '')} {clip.get('hashtags', '')}".strip()

    init_resp = requests.post(
        INIT_URL,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={
            "post_info": {"title": caption[:150], "privacy_level": "SELF_ONLY"},
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": size,
                "total_chunk_count": 1,
            },
        },
        timeout=60,
    ).json()

    if "data" not in init_resp or "upload_url" not in init_resp["data"]:
        return False, str(init_resp)

    upload_url = init_resp["data"]["upload_url"]
    with open(path, "rb") as f:
        put_resp = requests.put(
            upload_url,
            headers={"Content-Type": "video/mp4",
                      "Content-Range": f"bytes 0-{size-1}/{size}"},
            data=f,
            timeout=300,
        )
    if put_resp.status_code not in (200, 201):
        return False, f"upload failed: {put_resp.status_code} {put_resp.text}"

    return True, ("uploaded - lands in creator's TikTok inbox as a draft until your app "
                   "is audited for direct public posting")
