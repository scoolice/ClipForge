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
    """Returns a YouTube API client, signing in first if needed: reuses the
    saved token, refreshes it if it has expired, or opens the browser sign-in."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    credentials = None
    if os.path.exists(TOKEN_FILE):
        credentials = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            if not os.path.exists(CLIENT_SECRET_FILE):
                raise RuntimeError(
                    f"Missing {CLIENT_SECRET_FILE}. See poster/youtube.py setup instructions."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, SCOPES)
            # Without a time limit, a sign-in that never completes (closed tab, or Google's
            # "Access blocked" page, which never redirects back) blocks this post - and every
            # other pipeline job queued behind it - until Clip Forge is restarted.
            # port=0 lets the computer pick any free port for the sign-in to redirect back to.
            try:
                credentials = flow.run_local_server(port=0, timeout_seconds=SIGN_IN_TIMEOUT_SECONDS)
            except Exception as error:  # noqa: BLE001 - WSGITimeoutError, or the user denying access
                raise RuntimeError(
                    f"YouTube sign-in wasn't completed ({error.__class__.__name__}). If Google showed "
                    "'Access blocked: ... has not completed the Google verification process', add "
                    "the Google account you sign in with as a Test user (Google Cloud Console -> "
                    "Google Auth Platform -> Audience -> Test users), then post again."
                ) from error
        # Save the sign-in so future posts don't need the browser.
        with open(TOKEN_FILE, "w", encoding="utf-8") as token_file:
            token_file.write(credentials.to_json())
    return build("youtube", "v3", credentials=credentials)


def connect():
    """Runs the one-time Google sign-in now (from Settings), instead of waiting
    for the first post to trigger it."""
    _get_service()


def post(cfg, clip, platform="youtube"):
    """Uploads the clip as a public YouTube Short. Returns (ok, video URL)."""
    from googleapiclient.http import MediaFileUpload

    service = _get_service()
    title = clip["title"] or clip["original_filename"]
    if "#shorts" not in title.lower():
        # YouTube titles max out at 100 characters. Shorten the title first so the
        # " #Shorts" tag (8 characters) is never the part that gets cut off.
        shorts_tag = " #Shorts"
        title = title[: 100 - len(shorts_tag)].rstrip() + shorts_tag
    tags = [tag.strip() for tag in (clip.get("youtube_tags") or "").split(",") if tag.strip()]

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

    # A resumable upload is sent piece by piece; next_chunk() returns a response
    # only once the whole video has arrived. (chunksize=-1 above sends it in one piece.)
    response = None
    while response is None:
        _progress, response = request.next_chunk()
    video_id = response.get("id")
    return True, f"https://youtube.com/shorts/{video_id}"
