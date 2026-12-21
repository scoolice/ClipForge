"""Facebook Page + Instagram Reels poster (Meta Graph API).

Setup is done on Settings -> Posting -> Facebook / Instagram, which have
step-by-step guides and boxes for the credentials.

Instagram's Content Publishing API downloads the video from a URL at publish time
rather than accepting an upload. Clip Forge handles that by uploading the clip to
a storage bucket first and passing Instagram a short-lived signed link (see
poster/storage.py), or - if you have your own public web folder that the converted
clips are synced to - by pointing at META_PUBLIC_VIDEO_URL_BASE.
"""
import os
import time
import requests

from poster import storage

GRAPH = "https://graph.facebook.com/v20.0"  # base address of Meta's Graph API


def _read_json(response):
    """The response body as a dict. Meta normally answers in JSON, even for errors,
    but an outage or proxy can send back an HTML page instead. Calling .json() on
    that raises a confusing "Expecting value" error, so turn it into a message that
    says what actually came back."""
    try:
        return response.json()
    except ValueError:
        body = response.text.strip().replace("\n", " ")[:300]
        return {"error": f"Meta returned HTTP {response.status_code} with a non-JSON reply: {body}"}


def _post_facebook(clip, page_id, token):
    """Uploads the video file straight to the Facebook Page."""
    caption = f"{clip.get('title', '')}\n{clip.get('caption', '')}\n{clip.get('hashtags', '')}"
    with open(clip["converted_path"], "rb") as video_file:
        response = requests.post(
            f"{GRAPH}/{page_id}/videos",
            data={"description": caption, "access_token": token},
            files={"source": video_file},
            timeout=300,
        )
    response_data = _read_json(response)
    if "id" in response_data:
        return True, f"https://facebook.com/{response_data['id']}"
    return False, str(response_data)


def _post_instagram(clip, ig_user_id, token, public_video_url):
    """Publishes a Reel in three steps: create a media "container" pointing at
    the video's URL, wait for Instagram to download and process it, then publish."""
    caption = f"{clip.get('title', '')}\n{clip.get('caption', '')}\n{clip.get('hashtags', '')}"
    create = _read_json(requests.post(
        f"{GRAPH}/{ig_user_id}/media",
        data={"media_type": "REELS", "video_url": public_video_url,
              "caption": caption, "access_token": token},
        timeout=120,
    ))
    if "id" not in create:
        return False, str(create)
    container_id = create["id"]

    # Instagram downloads and processes the video in the background.
    # Check every 5 seconds, up to 60 times (5 minutes). The "else" on this for
    # loop runs only if the loop finished without hitting "break".
    for _ in range(60):
        status = _read_json(requests.get(
            f"{GRAPH}/{container_id}", params={"fields": "status_code,status", "access_token": token},
            timeout=30,
        ))
        if status.get("status_code") == "FINISHED":
            break
        if status.get("status_code") == "ERROR":
            return False, f"Instagram couldn't process the video: {status.get('status') or status}"
        time.sleep(5)
    else:
        return False, "Instagram was still processing the video after 5 minutes"

    publish = _read_json(requests.post(
        f"{GRAPH}/{ig_user_id}/media_publish",
        data={"creation_id": container_id, "access_token": token},
        timeout=60,
    ))
    if "id" not in publish:
        return False, str(publish)
    # the publish call only returns a media id - ask for the post's link so the
    # Posted page can open it
    try:
        media = _read_json(requests.get(
            f"{GRAPH}/{publish['id']}", params={"fields": "permalink", "access_token": token},
            timeout=30,
        ))
        if media.get("permalink"):
            return True, media["permalink"]
    except (requests.RequestException, ValueError):
        pass
    return True, f"instagram media id {publish['id']}"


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
            return False, "missing META_IG_USER_ID - add it under Settings -> Posting -> Instagram"
        if storage.configured():
            key = f"clip-forge/{os.path.basename(clip['converted_path'])}"  # the file's name in the bucket
            url, delete = storage.upload_temporary(clip["converted_path"], key)
            try:
                return _post_instagram(clip, ig_user_id, token, url)
            finally:
                try:
                    delete()  # Instagram has its own copy by now (or failed) - don't leave it in the bucket
                except Exception:  # noqa: BLE001
                    pass
        if public_video_url:
            url = f"{public_video_url.rstrip('/')}/{os.path.basename(clip['converted_path'])}"
            return _post_instagram(clip, ig_user_id, token, url)
        return False, ("Instagram needs somewhere to download the video from - set up video hosting "
                       "under Settings -> Posting -> Instagram")

    return False, f"unknown platform {platform}"
