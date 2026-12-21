"""Defines every individual field the Settings page exposes: its dotted path in
config.yaml, its type (for parsing/validation), a sensible default (for filling
in gaps when an older config.yaml predates a field), and which tab it belongs to.

Adding a new setting to the Settings page means adding one line here plus one
input in templates/settings.html - the get/set/validate logic is generic and
works off this schema rather than a hardcoded field-by-field if/elif chain.
"""

# type: "int" | "float" | "bool" | "str" | "str_or_none" | "list_str"
FIELDS = [
    # path, type, tab, default
    ("video.min_duration_seconds", "int", "video", 30),
    ("video.max_duration_seconds", "int", "video", 90),
    ("video.trim_strategy", "str", "video", "start"),
    ("video.target_width", "int", "video", 1080),
    ("video.target_height", "int", "video", 1920),
    ("video.target_fps", "int", "video", 30),
    ("video.audio_loudnorm", "bool", "video", True),
    ("video.audio_loudnorm_i", "float", "video", -25),
    ("video.audio_loudnorm_tp", "float", "video", -2.0),
    ("video.audio_loudnorm_lra", "float", "video", 11),
    ("video.overlay_image", "str_or_none", "video", None),
    ("video.overlay_position", "str", "video", "top-left"),
    ("video.overlay_margin", "int", "video", 24),
    ("video.allowed_extensions", "list_str", "video", [".mp4", ".mov", ".mkv", ".avi", ".webm"]),

    ("gemini.api_key_env", "str", "gemini", "GEMINI_API_KEY"),
    ("gemini.model", "str", "gemini", "gemini-3.6-flash"),
    ("gemini.fallback_models", "list_str", "gemini",
     ['gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.5-flash', 'gemini-3-flash-preview', 'gemini-2.5-flash',
      'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite', 'gemini-2.5-flash-lite']),
    ("gemini.reject_below_score", "int", "gemini", 4),
    ("gemini.reject_on_music", "bool", "gemini", True),
    ("gemini.reject_on_risky_voice", "bool", "gemini", True),
    ("gemini.request_timeout_seconds", "int", "gemini", 180),
    ("gemini.max_retries", "int", "gemini", 3),
    ("gemini.retry_backoff_seconds", "float", "gemini", 5),

    ("metadata.title_max_chars", "int", "metadata", 70),
    ("metadata.hashtag_count", "int", "metadata", 10),
    ("metadata.brand_tag", "str", "metadata", ""),
    ("metadata.game_context", "str", "metadata", ""),

    ("posting.enabled", "bool", "posting", True),
    ("posting.dry_run", "bool", "posting", True),
    ("posting.daily_time", "str", "posting", "19:00"),
    ("posting.timezone", "str", "posting", "America/New_York"),
    ("posting.accounts.youtube.enabled", "bool", "posting", False),
    ("posting.accounts.facebook.enabled", "bool", "posting", False),
    ("posting.accounts.instagram.enabled", "bool", "posting", False),
    ("posting.accounts.tiktok.enabled", "bool", "posting", False),
    ("posting.accounts.twitter.enabled", "bool", "posting", False),

    ("discord.enabled", "bool", "discord", False),
    ("discord.bot_token_env", "str", "discord", "DISCORD_BOT_TOKEN"),
    ("discord.channel_id", "int", "discord", 0),
    ("discord.allowed_extensions", "list_str", "discord", [".mp4", ".mov", ".mkv", ".webm"]),
    ("discord.backfill_on_startup", "bool", "discord", True),
    ("discord.max_backfill_messages", "int", "discord", 200),
    ("discord.watch_links", "bool", "discord", True),
    ("discord.max_link_download_mb", "int", "discord", 200),

    ("paths.inbox", "str", "server", "./data/inbox"),
    ("paths.converted", "str", "server", "./data/converted"),
    ("paths.thumbnails", "str", "server", "./data/thumbnails"),
    ("paths.logs", "str", "server", "./data/logs"),
    ("paths.db", "str", "server", "./data/clipforge.db"),
    ("pipeline.run_interval_minutes", "int", "server", 60),
    ("pipeline.host", "str", "server", "127.0.0.1"),
    ("pipeline.port", "int", "server", 5151),
]

# Kept in config.yaml (and backfilled by ensure_defaults) but not shown on the
# Settings page - internal plumbing nobody should need to change, like the
# *names* of the environment variables that hold secrets. Saving the Settings
# page leaves these untouched.
HIDDEN = {"gemini.api_key_env", "discord.bot_token_env"}

TABS = [
    ("video", "Video"),
    ("gemini", "AI / Gemini"),
    ("metadata", "Metadata"),
    ("posting", "Posting"),
    ("discord", "Discord"),
    ("server", "Paths & Server"),
]


def get_nested(data, dotted_path, default=None):
    """Looks up a value by a dotted path, e.g. "video.target_fps" reads
    data["video"]["target_fps"]. Returns default if any step is missing."""
    current = data
    for part in dotted_path.split("."):
        if current is None:
            return default
        try:
            current = current[part]
        except (KeyError, TypeError):
            return default
    return default if current is None else current


def set_nested(data, dotted_path, value):
    """Sets a value by a dotted path, creating any missing sections on the way."""
    parts = dotted_path.split(".")
    current = data
    for part in parts[:-1]:
        if part not in current or current[part] is None:
            current[part] = {}
        current = current[part]
    current[parts[-1]] = value


def ensure_defaults(data):
    """Fills in any field missing from an older config.yaml with its default,
    so the Settings page always has something sensible to display and save
    even for a config predating some of these fields.
    """
    for path, _field_type, _tab, default in FIELDS:
        if path == "video.overlay_image":
            continue  # None is a legitimate, intentional value here - never backfill it
        if get_nested(data, path) is None:
            set_nested(data, path, default)
    return data


def coerce(raw_str, field_type):
    """Converts the text typed into a Settings form field into the field's
    real type. int() and float() raise ValueError on bad input, which the
    caller reports back to the user."""
    if field_type == "int":
        return int(raw_str)
    if field_type == "float":
        return float(raw_str)
    if field_type == "list_str":
        # "a, b, ,c" -> ["a", "b", "c"]: split on commas and drop empty entries
        return [item.strip() for item in raw_str.split(",") if item.strip()]
    if field_type == "str_or_none":
        return raw_str.strip() or None
    return raw_str
