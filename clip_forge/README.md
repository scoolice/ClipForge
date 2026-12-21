# Clip Forge

A local pipeline that watches a folder for raw gameplay clips, converts them to
vertical 1080x1920 / 30fps / loudness-normalized clips (15-120s by default), sends them to Gemini
for a content/quality/copyright/profanity check, auto-generates titles/captions/
hashtags/tags, and gives you a review dashboard before anything goes out — plus
scheduled auto-posting to YouTube, Facebook, Instagram, TikTok, and Twitter/X.

## 1. Prerequisites

- **Python 3.10+**
- **ffmpeg** on your PATH — download from https://ffmpeg.org/download.html (Windows:
  grab a build, add its `bin` folder to PATH, confirm with `ffmpeg -version` in a
  new terminal).
- A **Google AI Studio** API key for Gemini (free tier works): https://aistudio.google.com/apikey

## 2. Install

```
cd clip_forge
python -m venv venv
venv\Scripts\activate        (Windows)   or   source venv/bin/activate   (Mac/Linux)
pip install -r requirements.txt
```

Or on Windows, just double-click **run.bat** — it creates the venv and installs
dependencies for you automatically every time.

## 3. Configure

Two ways to change settings:
- **Dashboard (recommended)**: run the app, open **Settings**, and edit values across the
  Video / AI / Metadata / Posting / Discord / Paths & Server tabs. Saves apply immediately
  for most settings (paths, server host/port, and Discord need a restart) and keep your
  `config.yaml` comments intact.
- **Directly**: open `config.yaml` in a text editor. Same file either way.

`config.yaml` holds your own settings and is **gitignored**. The repository ships
`config.yaml.example` instead, and Clip Forge copies it to `config.yaml` the first time it
starts if you don't have one. (You can also copy it by hand.) The template starts in a safe
state: `posting.dry_run: true`, every platform switched off, the Discord importer off, and no
brand tag. If you add a new setting, add it to `config.yaml.example` too, so other
installs get it.

Key things to set before your first run:
- `paths.inbox` — where you drop raw clips (defaults to `./data/inbox`)
- `video.*` — duration window, target resolution/fps, optional logo overlay
- `gemini.*` — model name and auto-reject thresholds
- `metadata.game_context` — optional fallback; Clip Forge detects the game per clip automatically
- `posting.*` — leave `dry_run: true` until you've wired up real platform credentials

**Gemini API key:** the first time you open the dashboard without one, Clip Forge shows a
**Setup** page. Paste your key from [Google AI Studio](https://aistudio.google.com/apikey)
and it's checked with Google, saved to `.env` (created from `.env.example` if needed) and
used immediately, with no restart. Clips that failed analysis for lack of a key are
re-analyzed automatically. To change the key later, open `/setup` (linked from
Settings → AI / Gemini).

You can also edit `.env` by hand: copy `.env.example` to `.env` in the project root and
fill in your key, then restart.
```
GEMINI_API_KEY=your-key-here
```
(Alternatively, set it as a real system environment variable - `setx GEMINI_API_KEY "your-key"`
on Windows - but a `.env` file avoids PATH/session quirks and is the recommended way.)

**Important:** secrets live in `.env`, never in `config.yaml`. The Setup page (Gemini key)
and the Discord tab's bot token box write to `.env` for you; for the posting platforms, add
their values to `.env` by hand as described below. (`config.yaml`'s `gemini.api_key_env` and
`discord.bot_token_env` hold the *names* of those variables - leave them as they are; they
aren't shown on the Settings page.)

## 4. Run it

```
python app.py
```
Then open **http://127.0.0.1:5151**. Drop video files into the inbox folder (or
click "Open Inbox Folder" on the dashboard), then click **Run Pipeline Now** —
or just wait, it auto-runs every `pipeline.run_interval_minutes` (default hourly).

While clips are being converted, analyzed and captioned they show on the
**In Pipeline** tab, along with any that failed a step (flagged, with the button
that fixes it). Once a clip has passed analysis and has captions it moves to the
**Review** tab, where you can correct the AI's game/score/flags, edit the
title/caption/hashtags/tags, and click **Approve** (moves to Queue) or **Reject**.
Approved clips post automatically once a day at `posting.daily_time`, or click
**Force Post Now** to post immediately.

The other tabs:
- **Queue**: approved clips in posting order (the daily post takes the first one). Drag
  and drop to reorder, move a clip to the top, sort by score/duration/date, filter, or
  click **Post Now** on a single clip.
- **Posted**: everything that went out, with links to each platform's post.
- **Rejected**: auto-rejected and manually rejected clips. **Restore** sends one back to
  Review.
- **Errors**: every clip with an unresolved failure, and a link to the tab where it can be
  fixed.

**Duplicates:** each inbox file is fingerprinted, and a file identical to one already
processed is rejected straight away (with the original's name as the reason), so the same
clip isn't posted twice.

## 5. Connecting real posting accounts

Each platform has real API requirements — these aren't optional config, they're how the
platforms work. Each platform has its own page under **Settings → Posting** with these
same steps, boxes to paste each credential into (saved to `.env` for you - secrets are never
shown again), and the switch to turn it on. The steps below describe the `.env` names if
you'd rather edit the file by hand. Keep `posting.dry_run` on until you've smoke-tested a real post: in dry run,
posting only logs what would be posted, uploads nothing, and sends the clip back to Review.

### YouTube

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and
   enable the **YouTube Data API v3**.
2. Create OAuth client credentials of type **Desktop app**. Download the JSON file and
   save it as `poster/youtube_client_secret.json` (this file is gitignored — never share it).
3. Turn on YouTube in **Settings → Posting → YouTube**, then run the pipeline. The first
   time it tries to post, a browser window opens asking you to log into the YouTube channel
   you want to post to. This creates `poster/youtube_token.json` so future posts don't need
   you to log in again.

No environment variables needed for YouTube — the two JSON files above handle auth.

### Twitter / X

1. Create a developer app at [developer.twitter.com](https://developer.twitter.com/).
   You need at least **Elevated** access or a paid API tier — the free tier can't upload video.
2. Generate an API key/secret and an access token/secret, both with read+write permissions.
3. Add these to your `.env` file:
   ```
   TWITTER_API_KEY=
   TWITTER_API_SECRET=
   TWITTER_ACCESS_TOKEN=
   TWITTER_ACCESS_SECRET=
   ```
4. Turn on Twitter/X in **Settings → Posting → Twitter / X**.

### Facebook

1. Create a Meta app at [developers.facebook.com](https://developers.facebook.com/) and
   add the **Facebook Login** product.
2. Generate a long-lived Page access token for the Facebook Page you want to post to.
3. Add to `.env`:
   ```
   META_PAGE_ID=
   META_PAGE_ACCESS_TOKEN=
   ```
4. Turn on Facebook in **Settings → Posting → Facebook**.

### Instagram

1. Same Meta app as Facebook, plus the **Instagram Graph API** product.
2. Link an Instagram **Business or Creator** account to that Facebook Page.
3. Add to `.env` (in addition to `META_PAGE_ACCESS_TOKEN` above):
   ```
   META_IG_USER_ID=
   META_PUBLIC_VIDEO_URL_BASE=
   ```
4. Turn on Instagram in **Settings → Posting → Instagram**.

**Video hosting:** Instagram's API downloads the video from a URL rather than accepting an
upload. Clip Forge uploads each clip to a storage bucket you provide (Cloudflare R2's free
tier, Amazon S3, or any S3-compatible service), gives Instagram a private link that expires
after an hour, and deletes the file afterwards - the bucket stays private. Set
`IG_STORAGE_BUCKET`, `IG_STORAGE_ACCESS_KEY_ID`, `IG_STORAGE_SECRET_ACCESS_KEY`, plus
`IG_STORAGE_ENDPOINT` (R2 and other non-Amazon providers) or `IG_STORAGE_REGION` (Amazon S3).
If you already sync converted clips to a public web folder, `META_PUBLIC_VIDEO_URL_BASE`
works instead.

### TikTok

1. Register an app at [developers.tiktok.com](https://developers.tiktok.com/) and apply
   for the **Content Posting API** scope (`video.publish`).
2. Complete TikTok's OAuth flow for the creator's account to get an access token. Add to `.env`:
   ```
   TIKTOK_ACCESS_TOKEN=
   ```
3. Turn on TikTok in **Settings → Posting → TikTok**.

**Sign-in renewal:** TikTok access tokens expire after 24 hours. Enter your app's client key,
client secret and redirect URI in **Settings → Posting → TikTok** and click **Connect TikTok**;
Clip Forge then stores a refresh token (valid for a year) and renews the sign-in before every
post.

**Important limitation:** until TikTok audits and approves your app for public posting,
videos are posted as **private** (visible only to the account owner). This is a TikTok
platform restriction, not something Clip Forge can bypass.

### Quick reference

| Platform | Credentials location | Notes |
|---|---|---|
| YouTube | `poster/youtube_client_secret.json` + `poster/youtube_token.json` | Upload + Connect in Settings; uploads private until Google audit |
| Twitter/X | `.env` | Needs paid API plan for video |
| Facebook | `.env` | Long-lived Page token |
| Instagram | `.env` | Needs a storage bucket (or public folder) for video hosting |
| TikTok | `.env` | Auto-renewing sign-in; posts private until app is audited |

Each `poster/*.py` file also has these steps in its own docstring if you need to double-check anything.

## 6. Auto-importing clips from Discord

Clip Forge can watch a Discord channel and automatically pull in any video someone posts
there, straight into the inbox — no manual downloading/saving.

**Settings → Discord** walks through this step by step, with a status line and checklist
showing what's missing. In short:

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) →
   **New Application**.
2. **Bot** tab → **Reset Token** → paste the token into **Settings → Discord → Bot token**
   (it's checked with Discord and saved to `.env` as `DISCORD_BOT_TOKEN`).
3. **Bot** tab → enable **MESSAGE CONTENT INTENT** under Privileged Gateway Intents.
4. **OAuth2 → URL Generator** → check scope **bot**, permissions **View Channels** and
   **Read Message History** → open the generated URL and invite the bot to your server.
5. In Discord: **User Settings → Advanced** → enable **Developer Mode**, then right-click
   the channel you want watched → **Copy Channel ID** → paste it into **Channel ID**.
6. Tick **Enabled** and save. The bot connects straight away; the Discord tab shows
   `Connected as ..., watching #channel` (or exactly what's wrong). Switching an
   already-connected bot to a different token or channel needs a restart.

On startup it backfills recent videos from channel history (so nothing posted while Clip
Forge was offline gets missed), then watches live for new posts. Full setup notes are also
in `discord_watcher.py`.

**Links, not just uploaded files:** by default (`discord.watch_links: true`), the bot also
tries to download videos from links posted in the channel — YouTube, Twitter/X, Streamable,
Medal.tv, Twitch clips, direct video URLs, and hundreds of other sites, via
[yt-dlp](https://github.com/yt-dlp/yt-dlp). Run `pip install -U yt-dlp` to enable this (it's
optional — file attachments work without it). Links that don't point to a video are silently
skipped, which is expected since most links people post in a chat aren't clips.

## 7. Project layout

```
app.py                  Flask dashboard/review/queue/settings UI + scheduler
discord_watcher.py      Optional: watches a Discord channel and auto-imports videos and links
pipeline.py             CLI + orchestrator: python pipeline.py run_all | post [--force]
stage1_convert.py       ffmpeg conversion (trim, vertical crop, fps, loudnorm) + duplicate detection
stage2_analyze.py       Gemini quality/copyright/profanity analysis + auto-reject + model fallback
stage3_metadata.py      Gemini title/caption/hashtags/tags generation
poster/                 One module per platform, the dispatcher, and storage.py (Instagram hosting)
db.py                   SQLite clip tracking (statuses, errors, queue order)
config.py               Loads config.yaml and .env
config_fields.py        Field definitions for the Settings page
activity.py, logger.py  Live "what's running" indicator and logging
templates/, static/     Dashboard UI
config.yaml.example     Template for config.yaml (copied on first run)
config.yaml             Your non-secret settings (gitignored)
.env.example            Template for API keys and tokens (copy to .env)
data/                   inbox, converted clips, thumbnails, logs, sqlite db (gitignored)
```

## 8. Command line

```
python pipeline.py run_all      # run convert -> analyze -> metadata once
python pipeline.py post         # post the oldest queued clip (respects posting.enabled)
python pipeline.py post --force # post even if posting.enabled is false
```

## Notes / limitations

- The "highlight" trimming is currently simple (start-of-clip or middle, per
  `video.trim_strategy`) — it doesn't detect the most exciting moment. If you want
  smarter clipping, that'd be a stage 1.5 using Gemini to pick the best window
  before converting.
- Gemini video analysis costs API usage per clip — check current pricing at
  ai.google.dev/pricing.
