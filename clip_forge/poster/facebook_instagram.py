"""Facebook Page + Instagram Reels poster (Meta Graph API).

Setup (one time):
1. Create a Meta app at developers.facebook.com, add the "Facebook Login" and
   "Instagram Graph API" products.
2. Get a long-lived Page access token for the Facebook Page you post to
   (and, for Instagram, link an Instagram Business/Creator account to that Page).
3. Set environment variables:
     META_PAGE_ID, META_PAGE_ACCESS_TOKEN, META_IG_USER_ID (only needed if instagram enabled)
4. Set posting.accounts.facebook / instagram enabled: true in config.yaml.

Note: Instagram's Content Publishing API needs the video reachable at a public URL during
publish. If Clip Forge is running purely locally with no public host, Instagram posting will
fail until you either (a) run this on a machine/server with a public URL for the converted
folder, or (b) add your own upload-to-cloud-storage step before calling this module.
"""
import os
import time
import requests

GRAPH = "https://graph.facebook.com/v20.0"


def _post_facebook(clip, page_id, token):
    caption = f"{clip.get('title', '')}\n{clip.get('caption', '')}\n{clip.get('hashtags', '')}"
    with open(clip["converted_path"], "rb") as f:
        resp = requests.post(
            f"{GRAPH}/{page_id}/videos",
            data={"description": caption, "access_token": token},
            files={"source": f},
            timeout=300,
        )
    data = resp.json()
    if "id" in data:
        return True, f"https://facebook.com/{data['id']}"
    return False, str(data)


def _post_instagram(clip, ig_user_id, token, public_video_url):
    caption = f"{clip.get('title', '')}\n{clip.get('caption', '')}\n{clip.get('hashtags', '')}"
    create = requests.post(
        f"{GRAPH}/{ig_user_id}/media",
        data={"media_type": "REELS", "video_url": public_video_url,
              "caption": caption, "access_token": token},
        timeout=120,
    ).json()
    if "id" not in create:
        return False, str(create)
    container_id = create["id"]

    for _ in range(30):
        status = requests.get(
            f"{GRAPH}/{container_id}", params={"fields": "status_code", "access_token": token}
        ).json()
        if status.get("status_code") == "FINISHED":
            break
        time.sleep(5)

    publish = requests.post(
        f"{GRAPH}/{ig_user_id}/media_publish",
        data={"creation_id": container_id, "access_token": token},
        timeout=60,
    ).json()
    if "id" in publish:
        return True, f"instagram media id {publish['id']}"
    return False, str(publish)


def post(cfg, clip, platform="facebook"):
    token = os.environ.get("META_PAGE_ACCESS_TOKEN")
    if not token:
        return False, "missing META_PAGE_ACCESS_TOKEN environment variable"

    if platform == "facebook":
        page_id = os.environ.get("META_PAGE_ID")
        if not page_id:
            return False, "missing META_PAGE_ID environment variable"
        return _post_facebook(clip, page_id, token)

    if platform == "instagram":
        ig_user_id = os.environ.get("META_IG_USER_ID")
        public_video_url = os.environ.get("META_PUBLIC_VIDEO_URL_BASE")
        if not ig_user_id:
            return False, "missing META_IG_USER_ID environment variable"
        if not public_video_url:
            return False, ("missing META_PUBLIC_VIDEO_URL_BASE - Instagram requires a public URL "
                            "to fetch the video from (see poster/facebook_instagram.py notes)")
        url = f"{public_video_url.rstrip('/')}/{os.path.basename(clip['converted_path'])}"
        return _post_instagram(clip, ig_user_id, token, url)

    return False, f"unknown platform {platform}"
