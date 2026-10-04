"""Watches a Discord channel and automatically downloads video attachments AND
videos linked in message text (YouTube, Twitter/X, Streamable, Medal.tv, Twitch
clips, direct video URLs, and hundreds of other sites via yt-dlp) into the Clip
Forge inbox folder as new messages are posted - so clips people share in Discord
flow straight into the pipeline without anyone manually saving files.

Setup (one time):
1. Go to https://discord.com/developers/applications and click "New Application".
2. In the left sidebar, click "Bot". Under "Privileged Gateway Intents", enable
   "MESSAGE CONTENT INTENT" (required to reliably read message attachments and text).
3. On the same Bot page, click "Reset Token" to get a bot token. Add it to your
   .env file:
     DISCORD_BOT_TOKEN=your-bot-token-here
4. In the left sidebar, click "OAuth2" -> "URL Generator". Under "Scopes" check
   "bot". Under "Bot Permissions" check "View Channel" and "Read Message History".
   Copy the generated URL, open it in a browser, and invite the bot to your server.
5. In Discord itself: User Settings -> Advanced -> enable "Developer Mode".
   Then right-click the channel you want watched -> "Copy Channel ID".
6. Paste that ID into Settings -> Discord -> Channel ID, and tick Enabled.
7. If you want links (not just uploaded files) picked up too, run:
     pip install -U yt-dlp
   and leave "also download videos from links" ticked (the default).
8. Save. The bot connects in the background; Settings -> Discord shows its
   status ("Connected as ..."), as does the dashboard's Recent Activity.

Settings -> Discord walks through all of this too, and has a box to paste the
bot token into instead of editing .env by hand.

The bot only reads the one channel you configure - it does not respond to
commands or post anything back to Discord.
"""
import os
import re
import glob
import asyncio
import threading

from logger import get_logger

_bot_thread = None
_started = False

# Shown on Settings -> Discord. state: off | error | connecting | connected
_status = {"state": "off", "detail": "Discord import is switched off."}
_status_lock = threading.Lock()


def _set_status(state, detail):
    with _status_lock:
        _status.update(state=state, detail=detail)


def status():
    with _status_lock:
        return dict(_status)


def is_running():
    return _started


def check_bot_token(token):
    """Asks Discord who the token belongs to, to confirm it works before it's saved.
    Returns (True, bot name), (False, reason) if Discord rejected it, or
    (None, reason) if it couldn't be checked right now."""
    import requests
    try:
        resp = requests.get("https://discord.com/api/v10/users/@me",
                            headers={"Authorization": f"Bot {token}"}, timeout=15)
    except Exception as e:  # noqa: BLE001
        return None, str(e)
    if resp.status_code == 200:
        return True, resp.json().get("username", "your bot")
    if resp.status_code == 401:
        return False, ("Discord says that token isn't valid. On the Bot page, click Reset Token "
                       "and copy the new one - make sure it's the bot token, not the application ID "
                       "or client secret.")
    return None, f"Discord answered with HTTP {resp.status_code}"

URL_RE = re.compile(r"https?://\S+")
MAX_LINKS_PER_MESSAGE = 5  # avoid a message with dozens of unrelated links triggering dozens of attempts

# Downloads are written here first and only moved into the inbox once complete.
# Writing straight into the inbox let a pipeline run grab a half-downloaded file,
# and yt-dlp's intermediate pieces (e.g. "name.f137.mp4") match the inbox's video
# extensions too. Stage 1 only lists the inbox's top level, so it never sees this.
STAGING_DIRNAME = ".discord_downloading"


def _safe_filename(message_id, attachment_filename):
    # Discord attachment filenames are often generic (e.g. "video.mp4") and can
    # collide across different posts, so prefix with the message id to guarantee
    # every saved file is unique and traceable back to its source message.
    base = re.sub(r"[^A-Za-z0-9_.-]", "_", attachment_filename)
    return f"discord_{message_id}_{base}"


def _clear_staged(staging, base_name):
    for leftover in glob.glob(os.path.join(staging, f"{glob.escape(base_name)}.*")):
        try:
            os.remove(leftover)
        except OSError:
            pass


def _download_link_sync(url, inbox, base_name, max_size_mb):
    """Runs in a worker thread (see _try_download_link) since yt-dlp's download
    call is blocking and would otherwise stall the Discord connection's event
    loop for the duration of the download. Returns the final path in the inbox.
    """
    import yt_dlp
    staging = os.path.join(inbox, STAGING_DIRNAME)
    os.makedirs(staging, exist_ok=True)
    _clear_staged(staging, base_name)  # pieces left behind by an earlier interrupted attempt
    outtmpl = os.path.join(staging, f"{base_name}.%(ext)s")
    ydl_opts = {
        "outtmpl": outtmpl,
        "format": "bv*[ext=mp4]+ba[ext=m4a]/mp4/best",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 2,
        "noplaylist": True,
    }
    if max_size_mb:
        ydl_opts["max_filesize"] = max_size_mb * 1024 * 1024
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(url, download=True)
        # prepare_filename() can report the pre-merge name when yt-dlp merges separate
        # video+audio streams, so look for what actually landed on disk instead
        finished = [f for f in glob.glob(os.path.join(staging, f"{glob.escape(base_name)}.*"))
                    if not f.endswith((".part", ".ytdl", ".temp"))
                    and not re.search(r"\.f\d+\.\w+$", f)]
        if not finished:
            return None
        dst = os.path.join(inbox, os.path.basename(finished[0]))
        os.replace(finished[0], dst)
        return dst
    finally:
        _clear_staged(staging, base_name)


def start_discord_watcher(cfg):
    """Starts the Discord bot in a background thread, if enabled in config.
    Safe to call once at app startup; does nothing if discord.enabled is false.
    Safe to call more than once - only the first call actually starts anything.
    """
    global _bot_thread, _started
    if _started:
        return
    dcfg = cfg.get("discord") or {}
    if not dcfg.get("enabled"):
        _set_status("off", "Discord import is switched off.")
        return

    logger = get_logger(cfg, "clip_forge.discord")

    token_env = dcfg.get("bot_token_env", "DISCORD_BOT_TOKEN")
    token = (os.environ.get(token_env) or "").strip()
    if not token:
        msg = "No bot token saved yet - paste it into Settings -> Discord."
        logger.error(f"Discord watcher is enabled but {msg}")
        _set_status("error", msg)
        return

    channel_id = dcfg.get("channel_id")
    if not channel_id:
        msg = "No channel ID set yet - add it in Settings -> Discord."
        logger.error(f"Discord watcher is enabled but {msg}")
        _set_status("error", msg)
        return

    try:
        import discord
    except ImportError:
        msg = "discord.py isn't installed. Run: pip install -U discord.py (run.bat does this automatically)."
        logger.error(msg)
        _set_status("error", msg)
        return

    watch_links = dcfg.get("watch_links", True)
    if watch_links:
        try:
            import yt_dlp  # noqa: F401
        except ImportError:
            logger.error(
                "discord.watch_links is enabled but yt-dlp is not installed - links in "
                "messages will be ignored (file attachments still work). Run: pip install -U yt-dlp"
            )
            watch_links = False

    exts = tuple(e.lower() for e in dcfg.get("allowed_extensions", [".mp4", ".mov", ".mkv", ".webm"]))
    max_link_mb = dcfg.get("max_link_download_mb", 200)
    inbox = cfg["paths"]["inbox"]

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    async def _save_attachment(message_id, attachment):
        fname = _safe_filename(message_id, attachment.filename)
        dst = os.path.join(inbox, fname)
        if os.path.exists(dst):
            return False
        # ".part" doesn't match any video extension, so stage 1 ignores the file until
        # the rename below makes it appear, complete, under its real name
        tmp = dst + ".part"
        try:
            await attachment.save(tmp)
            os.replace(tmp, dst)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        logger.info(f"discord: saved '{attachment.filename}' from message {message_id} as '{fname}'")
        return True

    async def _try_download_link(url, message_id, idx):
        base_name = f"discord_link_{message_id}_{idx}"
        if glob.glob(os.path.join(inbox, f"{base_name}.*")):
            return False  # already downloaded this one (e.g. from a previous backfill)
        loop = asyncio.get_event_loop()
        try:
            path = await loop.run_in_executor(
                None, _download_link_sync, url, inbox, base_name, max_link_mb
            )
            if path and os.path.exists(path):
                logger.info(f"discord: downloaded video from a link in message {message_id} "
                            f"-> '{os.path.basename(path)}'")
                return True
        except Exception as e:  # noqa: BLE001
            # most links posted in a chat channel aren't videos at all (a github link, a meme
            # image, a website) - that's normal and expected, so this stays at info level
            # rather than error level, which would make the log look like something's broken.
            logger.info(f"discord: no downloadable video at a link in message {message_id} "
                        f"({e.__class__.__name__}) - skipping")
        return False

    async def _process_message_links(message):
        if not watch_links:
            return
        urls = URL_RE.findall(message.content or "")[:MAX_LINKS_PER_MESSAGE]
        for idx, url in enumerate(urls):
            await _try_download_link(url, message.id, idx)

    @client.event
    async def on_ready():
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        except Exception as e:  # noqa: BLE001
            msg = (f"Connected as {client.user}, but can't see channel {channel_id} ({e.__class__.__name__}). "
                   "Check the channel ID, and that the bot was invited to that server and can view the channel.")
            logger.error(f"discord: {msg}")
            _set_status("error", msg)
            return
        where = f"#{channel.name}" + (f" in {channel.guild.name}" if getattr(channel, "guild", None) else "")
        logger.info(f"discord: connected as {client.user}, watching {where}")
        _set_status("connected", f"Connected as {client.user}, watching {where}.")
        if dcfg.get("backfill_on_startup", True):
            try:
                limit = dcfg.get("max_backfill_messages", 200)
                saved = 0
                async for message in channel.history(limit=limit):
                    for att in message.attachments:
                        if att.filename.lower().endswith(exts):
                            if await _save_attachment(message.id, att):
                                saved += 1
                    await _process_message_links(message)
                if saved:
                    logger.info(f"discord: backfilled {saved} video(s) from channel history")
            except Exception as e:  # noqa: BLE001
                logger.error(f"discord: backfill failed - {e}")

    @client.event
    async def on_message(message):
        if message.channel.id != channel_id:
            return
        for att in message.attachments:
            if att.filename.lower().endswith(exts):
                await _save_attachment(message.id, att)
        await _process_message_links(message)

    def _run():
        global _started
        try:
            client.run(token, log_handler=None)
        except discord.LoginFailure:
            msg = "Discord rejected the bot token. Reset it on the Bot page and paste the new one into Settings -> Discord."
            logger.error(f"discord: {msg}")
            _set_status("error", msg)
        except discord.PrivilegedIntentsRequired:
            msg = ("The bot's Message Content Intent isn't switched on. Developer Portal -> your app -> Bot -> "
                   "Privileged Gateway Intents -> enable MESSAGE CONTENT INTENT -> Save, then save Settings again.")
            logger.error(f"discord: {msg}")
            _set_status("error", msg)
        except Exception as e:  # noqa: BLE001
            logger.error(f"discord watcher crashed: {e}")
            _set_status("error", f"The Discord connection stopped: {e}")
        _started = False  # so fixing the problem and saving Settings can start it again

    _set_status("connecting", "Connecting to Discord...")
    _bot_thread = threading.Thread(target=_run, daemon=True, name="discord-watcher")
    _bot_thread.start()
    _started = True
    logger.info("discord: watcher thread starting...")
