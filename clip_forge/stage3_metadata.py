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
    mcfg = cfg["metadata"]
    gcfg = cfg["gemini"]
    models = [gcfg["model"]] + list(gcfg.get("fallback_models") or [])
    for m in models:
        validate_model_name(m)
    logger = logger or get_logger(cfg, "clip_forge.stage3")

    # prefer the game Gemini actually detected in the clip itself (stage 2); fall back
    # to the configured default only if detection came back empty, and if that's also
    # empty, let the model infer it from the description rather than assuming one game
    game_context = (game or "").strip() or mcfg.get("game_context", "").strip() \
        or "unknown - infer the game from the clip description"

    prompt = METADATA_PROMPT_TMPL.format(
        game_context=game_context,
        description=description,
        title_max=mcfg["title_max_chars"],
        hashtag_count=mcfg["hashtag_count"],
    )
    try:
        resp = call_with_model_fallback(
            lambda m: client.models.generate_content(model=m, contents=[prompt]),
            models,
            max_retries=gcfg.get("max_retries", 3),
            backoff_seconds=gcfg.get("retry_backoff_seconds", 5),
            logger=logger, context="generate_content (metadata)",
        )
    except AllModelsOutOfQuota:
        raise
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Gemini generate_content failed for model(s) {models!r}: {e}") from e
    text = resp.text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[1] if "\n" in text else text
        if text.lower().startswith("json"):
            text = text[4:]
    return json.loads(text)


def run(cfg, conn):
    logger = get_logger(cfg, "clip_forge.stage3")
    needing = [c for c in db.list_by_status(conn, "review") if not c.get("title") and c.get("description")]
    if not needing:
        logger.info("nothing needs metadata")
        return 0

    client = None
    processed = 0
    brand_tag = cfg["metadata"].get("brand_tag") or ""

    for n, clip in enumerate(needing, 1):
        clip_id = clip["id"]
        activity.step(f"writing captions for clip {n} of {len(needing)}")
        try:
            if client is None:
                client = _client(cfg)
            result = generate_metadata(cfg, client, clip.get("description") or "",
                                        game=clip.get("game"), logger=logger)
            title = result.get("title", "")[: cfg["metadata"]["title_max_chars"]]
            caption = result.get("caption", "")
            hashtags = " ".join(result.get("hashtags", []))
            if brand_tag and brand_tag not in hashtags:
                hashtags = f"{hashtags} {brand_tag}".strip()
            youtube_tags = ", ".join(result.get("youtube_tags", []))

            error_fields = {"error_message": None, "error_stage": None} \
                if clip.get("error_stage") == "metadata" else {}
            db.update_clip(conn, clip_id, title=title, caption=caption,
                            hashtags=hashtags, youtube_tags=youtube_tags, **error_fields)
            logger.info(f"{clip_id}: metadata generated - '{title}'")
            processed += 1
        except Exception as e:  # noqa: BLE001
            # flag it on the Review card - otherwise the clip just sits there with
            # blank fields and no hint why. The next pipeline run retries it too,
            # since it still has no title.
            db.update_clip(conn, clip_id, error_message=str(e), error_stage="metadata")
            logger.error(f"{clip_id}: metadata generation failed - {e}")

    return processed
