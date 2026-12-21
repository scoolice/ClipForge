"""Stage 3: generate a title, caption, hashtags and YouTube tags for clips
that have been analyzed (status='review') and have a description but no title yet.
"""
import json

import activity
import db
from logger import get_logger
from stage2_analyze import _client, validate_model_name, call_with_model_fallback, AllModelsOutOfQuota

METADATA_PROMPT_TMPL = """You are writing social media metadata for a short vertical gameplay clip.

Game: {game_context}
Clip description: {description}

Respond with ONLY a JSON object (no markdown fences, no extra text) with this exact shape:
{{
  "title": "<catchy title, max {title_max} characters, no clickbait lies>",
  "caption": "<one short punchy sentence for the social post caption>",
  "hashtags": ["#tag1", "#tag2", ... exactly {hashtag_count} relevant hashtags including the game name],
  "youtube_tags": ["tag one", "tag two", ... 10-15 plain (no #) SEO keyword tags for YouTube]
}}

Important: every hashtag and tag must be relevant to "{game_context}" specifically. Do not include
hashtags or tags for any other game, even if similar games share genre conventions.
"""


def generate_metadata(cfg, client, description, game=None, logger=None):
    """Asks Gemini for a title, caption, hashtags and YouTube tags for a clip,
    based on stage 2's description of it. Returns them as a dict."""
    metadata_settings = cfg["metadata"]
    gemini_settings = cfg["gemini"]
    models = [gemini_settings["model"]] + list(gemini_settings.get("fallback_models") or [])
    for model in models:
        validate_model_name(model)
    logger = logger or get_logger(cfg, "clip_forge.stage3")

    # prefer the game Gemini actually detected in the clip itself (stage 2); fall back
    # to the configured default only if detection came back empty, and if that's also
    # empty, let the model infer it from the description rather than assuming one game
    detected_game = (game or "").strip()
    # "or" also covers game_context being blank (null) in config.yaml, where .get()
    # would return None instead of the default "".
    configured_game = (metadata_settings.get("game_context") or "").strip()
    game_context = (detected_game
                    or configured_game
                    or "unknown - infer the game from the clip description")

    prompt = METADATA_PROMPT_TMPL.format(
        game_context=game_context,
        description=description,
        title_max=metadata_settings["title_max_chars"],
        hashtag_count=metadata_settings["hashtag_count"],
    )
    try:
        response = call_with_model_fallback(
            lambda model: client.models.generate_content(model=model, contents=[prompt]),
            models,
            max_retries=gemini_settings.get("max_retries", 3),
            backoff_seconds=gemini_settings.get("retry_backoff_seconds", 5),
            logger=logger, context="generate_content (metadata)",
        )
    except AllModelsOutOfQuota:
        raise
    except Exception as error:  # noqa: BLE001
        raise RuntimeError(f"Gemini generate_content failed for model(s) {models!r}: {error}") from error

    # Remove a markdown code fence if Gemini added one (see stage2_analyze.analyze_clip).
    text = response.text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if "\n" in text:
            text = text.split("\n", 1)[1]
        if text.lower().startswith("json"):
            text = text[4:]
    return json.loads(text)


def run(cfg, conn):
    """Writes metadata for every analyzed clip that doesn't have a title yet.
    Returns how many clips got metadata."""
    logger = get_logger(cfg, "clip_forge.stage3")
    review_clips = db.list_by_status(conn, "review")
    needing = [clip for clip in review_clips if not clip.get("title") and clip.get("description")]
    if not needing:
        logger.info("nothing needs metadata")
        return 0

    client = None  # created on the first clip, then reused for the rest
    processed = 0
    brand_tag = cfg["metadata"].get("brand_tag") or ""

    for clip_number, clip in enumerate(needing, 1):
        clip_id = clip["id"]
        activity.step(f"writing captions for clip {clip_number} of {len(needing)}")
        try:
            if client is None:
                client = _client(cfg)
            result = generate_metadata(cfg, client, clip.get("description") or "",
                                        game=clip.get("game"), logger=logger)
            # Cut the title to the limit in case Gemini ignored it.
            title = result.get("title", "")[: cfg["metadata"]["title_max_chars"]]
            caption = result.get("caption", "")
            hashtags = " ".join(result.get("hashtags", []))
            if brand_tag and brand_tag not in hashtags:
                hashtags = f"{hashtags} {brand_tag}".strip()
            youtube_tags = ", ".join(result.get("youtube_tags", []))

            # Clear only a caption error; any other error still needs attention.
            if clip.get("error_stage") in ("metadata", "metadata_quota"):
                error_fields = {"error_message": None, "error_stage": None}
            else:
                error_fields = {}
            db.update_clip(conn, clip_id, title=title, caption=caption,
                            hashtags=hashtags, youtube_tags=youtube_tags, **error_fields)
            logger.info(f"{clip_id}: metadata generated - '{title}'")
            processed += 1
        except AllModelsOutOfQuota as error:
            # Not the clip's fault: every Gemini model has used up its daily requests.
            # It has its own stage (not "quota", which stage 2 uses) so stage 2 doesn't
            # re-analyze an already-analyzed clip. The clip still has no title, so the
            # next pipeline run tries its captions again once a model has quota.
            db.update_clip(conn, clip_id, error_message=str(error), error_stage="metadata_quota")
            logger.warning(f"{clip_id}: caption generation postponed - {error}")
        except Exception as error:  # noqa: BLE001
            # flag it on the Review card - otherwise the clip just sits there with
            # blank fields and no hint why. The next pipeline run retries it too,
            # since it still has no title.
            db.update_clip(conn, clip_id, error_message=str(error), error_stage="metadata")
            logger.error(f"{clip_id}: metadata generation failed - {error}")

    return processed
