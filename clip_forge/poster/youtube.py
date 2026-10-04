"""YouTube Shorts poster.

Setup (one time):
1. In Google Cloud Console, create a project, enable the "YouTube Data API v3".
2. Create OAuth client credentials (type: Desktop app). Download the JSON as
   `poster/youtube_client_secret.json` (this filename is gitignored/local only - never share it).
3. First time you post, a browser window will open asking you to log into the YouTube
   channel you want to post to. This creates `poster/youtube_token.json` for future runs.
4. Set posting.accounts.youtube.enabled: true in config.yaml.
"""
import os

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRET_FILE = os.path.join(HERE, "youtube_client_secret.json")
TOKEN_FILE = os.path.join(HERE, "youtube_token.json")
SIGN_IN_TIMEOUT_SECONDS = 300


def _get_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CLIENT_SECRET_FILE):
                raise RuntimeError(
                    f"Missing {CLIENT_SECRET_FILE}. See poster/youtube.py setup instructions."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, SCOPES)
            # Without a time limit, a sign-in that never completes (closed tab, or Google's
            # "Access blocked" page, which never redirects back) blocks this post - and every
            # other pipeline job queued behind it - until Clip Forge is restarted.
            try:
                creds = flow.run_local_server(port=0, timeout_seconds=SIGN_IN_TIMEOUT_SECONDS)
            except Exception as e:  # noqa: BLE001 - WSGITimeoutError, or the user denying access
                raise RuntimeError(
                    f"YouTube sign-in wasn't completed ({e.__class__.__name__}). If Google showed "
                    "'Access blocked: ... has not completed the Google verification process', add "
                    "the Google account you sign in with as a Test user (Google Cloud Console -> "
                    "Google Auth Platform -> Audience -> Test users), then post again."
                ) from e
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def connect():
    """Runs the one-time Google sign-in now (from Settings), instead of waiting
    for the first post to trigger it."""
    _get_service()


def post(cfg, clip, platform="youtube"):
    from googleapiclient.http import MediaFileUpload

    service = _get_service()
    title = clip["title"] or clip["original_filename"]
    if "#shorts" not in title.lower():
        title = f"{title} #Shorts"
    tags = [t.strip() for t in (clip.get("youtube_tags") or "").split(",") if t.strip()]

    body = {
        "snippet": {
            "title": title[:100],
            "description": f"{clip.get('caption', '')}\n\n{clip.get('hashtags', '')}",
            "tags": tags,
            "categoryId": "20",  # Gaming
        },
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(clip["converted_path"], chunksize=-1, resumable=True, mimetype="video/mp4")
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
    video_id = response.get("id")
    return True, f"https://youtube.com/shorts/{video_id}"
