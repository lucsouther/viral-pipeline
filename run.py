"""Entrypoint: run the full pipeline end to end (plan.md §2).

    collect (both platforms, resilient) -> normalize -> upsert/dedup -> score -> digest

Usage:
    python run.py                 # use config.yaml limits, all platforms
    python run.py --limit 2       # tiny dev run
    python run.py --platforms tiktok
"""

from __future__ import annotations

import argparse
import logging
from typing import Any

from pipeline.collector import ACTOR_IDS, collect_all
from pipeline.config import load_config
from pipeline.db import count_posts, make_engine, upsert_posts
from pipeline.digest import build_digest
from pipeline.normalize import normalize_many
from pipeline.score import score_and_store

logger = logging.getLogger("run")


def run(
    platforms: list[str] | None = None,
    results_limit: int | None = None,
    cfg: Any | None = None,
    engine: Any | None = None,
    now: Any | None = None,
) -> dict[str, Any]:
    """Execute the pipeline. cfg/engine/now are injectable for testing; defaults load from
    disk / use the current time. `now` anchors scoring + the digest recency window."""
    cfg = cfg or load_config()
    engine = engine or make_engine(cfg.database_url)
    platforms = platforms or list(ACTOR_IDS.keys())

    logger.info("Collecting from %s (results_limit=%s)", platforms, results_limit)
    collected = collect_all(platforms, cfg, results_limit)

    rows: list[dict[str, Any]] = []
    total_raw = 0
    for platform, items in collected.items():
        logger.info("  %s: %d raw item(s)", platform, len(items))
        total_raw += len(items)
        rows.extend(normalize_many(platform, items))

    if not rows:
        # A valid state, not an error — exit cleanly (e.g. all platforms returned nothing).
        logger.warning("No items collected; nothing to store/score/digest.")
        return {"collected": 0, "stored": 0, "scored": 0, "digest": None}

    stored = upsert_posts(rows, engine)
    logger.info("Upserted %d row(s); DB total now %d", stored, count_posts(engine))

    scores = score_and_store(engine, cfg, now=now)
    top_score = max((s["composite_score"] for s in scores), default=0.0)
    logger.info("Scored %d row(s); top composite=%.3f", len(scores), top_score)

    digest = build_digest(engine, cfg, now=now)
    for plat, d in digest["platforms"].items():
        logger.info("Digest[%s]: %d recent + %d sleeper (slack=%s) -> %s",
                    plat, d["rows"], d["sleepers"], d["slack_posted"], d["html"])

    return {"collected": total_raw, "stored": stored, "scored": len(scores), "digest": digest}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the viral content discovery pipeline.")
    parser.add_argument("--platforms", nargs="+", choices=sorted(ACTOR_IDS), default=None,
                        help="platforms to collect (default: all)")
    parser.add_argument("--limit", type=int, default=None,
                        help="override results_limit per platform (use 2 during development)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    summary = run(platforms=args.platforms, results_limit=args.limit)
    logger.info("DONE: collected=%s stored=%s scored=%s",
                summary["collected"], summary["stored"], summary["scored"])


if __name__ == "__main__":
    main()
