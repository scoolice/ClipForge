"""Twitter/X poster.

Setup (one time):
1. Create a developer app at developer.twitter.com. You need at minimum "Elevated" or a paid
   API tier that includes media (video) upload - the free tier cannot upload video.
2. Generate API key/secret and Access token/secret with read+write permissions.
3. Set these environment variables before running Clip Forge:
     TWITTER_API_KEY, TWITTER_API_SECRET, TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET
4. Set posting.accounts.twitter.enabled: true in config.yaml.
"""
import os


def post(cfg, clip, platform="twitter"):
    """Uploads the clip as a tweet. Returns (ok, tweet URL or error message)."""
    import tweepy

    api_key = os.environ.get("TWITTER_API_KEY")
    api_secret = os.environ.get("TWITTER_API_SECRET")
    access_token = os.environ.get("TWITTER_ACCESS_TOKEN")
    access_secret = os.environ.get("TWITTER_ACCESS_SECRET")
    if not all([api_key, api_secret, access_token, access_secret]):
        return False, "missing TWITTER_* environment variables (see poster/twitter.py)"

    auth = tweepy.OAuth1UserHandler(api_key, api_secret, access_token, access_secret)
    api_v1 = tweepy.API(auth)  # v1.1 still required for media upload
    client_v2 = tweepy.Client(
        consumer_key=api_key, consumer_secret=api_secret,
        access_token=access_token, access_token_secret=access_secret,
    )

    media = api_v1.media_upload(filename=clip["converted_path"], media_category="tweet_video")
    # Title on the first line, hashtags on the second, cut to the 280-character tweet limit.
    text = f"{clip.get('title', '')}\n{clip.get('hashtags', '')}".strip()[:280]
    response = client_v2.create_tweet(text=text, media_ids=[media.media_id])
    tweet_id = response.data.get("id")
    return True, f"https://twitter.com/i/web/status/{tweet_id}"
