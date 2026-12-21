"""Orchestrates the full Clip Forge pipeline: convert -> analyze -> metadata -> post."""
import sys

import config as cfgmod  # "cfgmod" so the name "cfg" stays free for the loaded settings
import db
import stage1_convert
import stage2_analyze
import stage3_metadata
from poster import post_clip
from logger import get_logger


def run_all(cfg=None, conn=None):
    """Runs stages 1-3 (convert, analyze, metadata) once and returns the clip
    counts per status. Posting is separate (run_post) because it runs on its
    own schedule."""
    cfg = cfg or cfgmod.load_config()
    conn = conn or db.connect(cfg)
    logger = get_logger(cfg, "clip_forge.run_all")

    logger.info("=" * 55)
    logger.info("Clip Forge pipeline run starting")
    logger.info("=" * 55)

    logger.info("--- stage 1 - convert ---")
    stage1_convert.run(cfg, conn)

    logger.info("--- stage 2 - analyze ---")
    stage2_analyze.run(cfg, conn)

    logger.info("--- stage 3 - metadata ---")
    stage3_metadata.run(cfg, conn)

    logger.info("pipeline run finished")
    return db.counts(conn)


def run_post(cfg=None, conn=None, force=False, clip_id=None):
    """Posts the oldest queued clip, or a specific queued clip if clip_id is given
    (the Queue page's Post Now button)."""
    cfg = cfg or cfgmod.load_config()
    conn = conn or db.connect(cfg)
    logger = get_logger(cfg, "clip_forge.stage5")

    if not cfg["posting"].get("enabled") and not force:
        logger.info("posting disabled in config -- nothing to do. Use --force to override.")
        return False

    if clip_id:
        clip = db.get_clip(conn, clip_id)
        if not clip or clip["status"] != "queue":
            logger.warning(f"post now: clip {clip_id} is no longer in the queue -- nothing posted")
            return False
    else:
        clip = db.next_queue_item(conn)
    if not clip:
        logger.info("queue is empty -- nothing to post")
        return False

    logger.info(f"posting {clip['original_filename']} (id {clip['id']})")
    was_posted = post_clip(cfg, conn, clip)
    if was_posted:
        remaining = len(db.list_by_status(conn, "queue"))
        logger.info(f"POSTED {clip['id']} -> posted. {remaining} clip(s) left in the queue.")
    return was_posted


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "run_all"
    if action == "run_all":
        print(run_all())
    elif action == "post":
        run_post(force="--force" in sys.argv)
    else:
        print("usage: python pipeline.py [run_all|post] [--force]")
