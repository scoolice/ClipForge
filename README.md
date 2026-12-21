# ClipForge

ClipForge turns raw gameplay recordings into short vertical clips and posts them to
social media, with a human review step before anything goes out. It runs locally on
your PC as a small Python/Flask app with a web dashboard.

Drop clips into a folder, or post them in a Discord channel, and ClipForge will:

1. **Convert** each one with ffmpeg to a 1080x1920, 30fps vertical clip, trimmed to your
   duration window, loudness-normalized, with an optional logo overlay. Exact duplicates
   are detected and skipped.
2. **Analyze** it with Google Gemini: which game it is, a 0–10 "postability" score, and
   flags for copyrighted music, risky voice chat, and footage that's too dark. Clips that
   fail your thresholds are rejected automatically.
3. **Write the metadata**: title, caption, hashtags and YouTube tags, tailored to the
   detected game.
4. **Wait for you** in the Review tab, where you can correct the AI, edit the text, and
   approve or reject.
5. **Post** approved clips from the queue once a day (or on demand) to YouTube Shorts,
   Facebook, Instagram Reels, TikTok and Twitter/X.

## Features

- **Dashboard** with live activity, clickable status tiles, and a one-click pipeline run
- **In Pipeline / Review / Queue / Posted / Rejected / Errors** tabs that follow each clip
  through its lifecycle. Failed clips stay visible, next to the button that fixes them
- **Queue control**: drag-and-drop ordering, move to top, sort, filters, and Post Now
- **Settings UI** for everything in `config.yaml` (comments are kept), plus credential
  boxes that write secrets to `.env`
- **Gemini model fallback**: if a model is overloaded or out of daily quota, the next one
  in your list is tried
- **Discord auto-import** of uploaded videos and links (YouTube, Medal, Streamable, Twitch
  clips and more, through yt-dlp), with a backfill of messages posted while the app was offline
- **Dry-run mode** that logs what would be posted without uploading anything
- **Platform helpers**: YouTube OAuth connect, TikTok token auto-renewal, and temporary
  private S3/R2 hosting for Instagram uploads

## Quick start

You need **Python 3.10+**, **ffmpeg** on your PATH, and a free
[Gemini API key](https://aistudio.google.com/apikey).

```
cd clip_forge
python -m venv venv
venv\Scripts\activate          # Windows  (Mac/Linux: source venv/bin/activate)
pip install -r requirements.txt
python app.py
```

On Windows you can double-click `clip_forge/run.bat` instead; it sets up the venv and
starts the app.

Open **http://127.0.0.1:5151**. On first launch a Setup page asks for your Gemini key.

Your settings live in `clip_forge/config.yaml`, which is gitignored. On first run it's
created from the committed template `clip_forge/config.yaml.example`, which ships with
dry run on and every platform and the Discord importer off. Leave `posting.dry_run: true`
until you've connected and tested your platform accounts.

## Documentation

The full guide is in **[clip_forge/README.md](clip_forge/README.md)**. It covers
configuration, how secrets are handled, per-platform posting setup (YouTube, Twitter/X,
Facebook, Instagram, TikTok), Discord import, the command line, and known limitations.

## Project layout

```
clip_forge/
  app.py                Flask dashboard, review/queue/settings UI, scheduler
  pipeline.py           Orchestrator + CLI (run_all | post [--force])
  stage1_convert.py     ffmpeg conversion and duplicate detection
  stage2_analyze.py     Gemini analysis, auto-reject, model fallback
  stage3_metadata.py    Gemini title/caption/hashtag generation
  poster/               One module per platform, plus the dispatcher and Instagram storage
  discord_watcher.py    Optional Discord channel importer
  db.py                 SQLite clip tracking
  config.py, config_fields.py   Config loading and Settings-page field definitions
  activity.py, logger.py        Live activity indicator and logging
  templates/, static/   Dashboard UI
  config.yaml.example   Template for config.yaml (your settings; gitignored, created on first run)
  .env.example          Template for API keys and tokens
```

## Tech stack

Python · Flask · APScheduler · SQLite · ffmpeg · Google Gen AI SDK (Gemini) · discord.py ·
yt-dlp · Google API client · Tweepy · boto3
