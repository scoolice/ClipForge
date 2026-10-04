"""TikTok poster (Content Posting API).

Setup is done on Settings -> Posting -> TikTok, which has a step-by-step guide.
In short:
1. Register an app at developers.tiktok.com with Login Kit + Content Posting API
   (scope video.publish), and a redirect URI.
2. Paste the app's client key, client secret and redirect URI into Settings.
3. Click "Connect TikTok", sign in, and paste back the address TikTok sends you to.
   That gives Clip Forge a refresh token (valid for a year), which it uses to get a
   fresh access token before every post - TikTok access tokens expire after 24 hours.

Until TikTok audits and approves your app for public posting, videos are posted as
private (visible only to the account owner) - a TikTok restriction this code can't
bypass. Alternatively a raw TIKTOK_ACCESS_TOKEN works too, but only for 24 hours.
"""
import os
import secrets
import urllib.parse

import requests

import config as cfgmod

INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
SCOPES = "user.info.basic,video.publish"


def _env(name):
    return (os.environ.get(name) or "").strip()


def can_connect():
    return all(_env(v) for v in ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REDIRECT_URI"))


def new_state():
    return secrets.token_urlsafe(16)


def authorize_url(state):
    """The TikTok sign-in page for the user to approve Clip Forge posting."""
    params = {"client_key": _env("TIKTOK_CLIENT_KEY"), "scope": SCOPES, "response_type": "code",
              "redirect_uri": _env("TIKTOK_REDIRECT_URI"), "state": state}
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def _save_tokens(data):
    if "access_token" not in data:
        raise RuntimeError(data.get("error_description") or data.get("error") or str(data))
    cfgmod.save_env_var("TIKTOK_ACCESS_TOKEN", data["access_token"])
    if data.get("refresh_token"):
        cfgmod.save_env_var("TIKTOK_REFRESH_TOKEN", data["refresh_token"])
    return data["access_token"]


def finish_connect(redirected_to, expected_state):
    """Takes the address TikTok redirected the browser to after sign-in (or just the
    code from it), swaps the code for tokens and saves them to .env."""
    text = (redirected_to or "").strip()
    query = urllib.parse.parse_qs(urllib.parse.urlparse(text).query) if "?" in text else {}
    if "error" in query:
        raise RuntimeError(f"TikTok sign-in was cancelled or refused ({query['error'][0]}).")
    if query:
        code = (query.get("code") or [""])[0]
        state = (query.get("state") or [""])[0]
        if expected_state and state != expected_state:
            raise RuntimeError("That sign-in address is from an older attempt - click the sign-in link again "
                               "and paste the new address.")
    else:
        code = text  # just the code was pasted
    if not code:
        raise RuntimeError("Couldn't find a code in that address - paste the full address from the browser's "
                           "address bar after signing in.")
    resp = requests.post(TOKEN_URL, data={
        "client_key": _env("TIKTOK_CLIENT_KEY"), "client_secret": _env("TIKTOK_CLIENT_SECRET"),
        "code": code, "grant_type": "authorization_code", "redirect_uri": _env("TIKTOK_REDIRECT_URI"),
    }, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    _save_tokens(resp.json())


def refresh_access_token():
    resp = requests.post(TOKEN_URL, data={
        "client_key": _env("TIKTOK_CLIENT_KEY"), "client_secret": _env("TIKTOK_CLIENT_SECRET"),
        "grant_type": "refresh_token", "refresh_token": _env("TIKTOK_REFRESH_TOKEN"),
    }, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    return _save_tokens(resp.json())


def _access_token():
    if _env("TIKTOK_REFRESH_TOKEN") and _env("TIKTOK_CLIENT_KEY") and _env("TIKTOK_CLIENT_SECRET"):
        try:
            return refresh_access_token(), None
        except Exception as e:  # noqa: BLE001
            # fall back to whatever access token we have - it may still be valid
            if _env("TIKTOK_ACCESS_TOKEN"):
                return _env("TIKTOK_ACCESS_TOKEN"), f"couldn't renew the TikTok token ({e})"
            raise RuntimeError(f"couldn't renew the TikTok token ({e}) - reconnect TikTok in Settings") from e
    return _env("TIKTOK_ACCESS_TOKEN"), None


def post(cfg, clip, platform="tiktok"):
    token, warning = _access_token()
    if not token:
        return False, "TikTok isn't connected - set it up under Settings -> Posting -> TikTok"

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
        detail = str(init_resp)
        return False, f"{detail} ({warning})" if warning else detail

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

    return True, ("uploaded as a private video (visible only to you) until your TikTok app is "
                   "audited for public posting")
