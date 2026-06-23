"""Collector: trigger Apify actors, poll to completion, fetch raw dataset items.

This module is deliberately agnostic about *output* — it returns raw actor items
untouched. Normalization (mapping into our unified schema) happens in normalize.py,
which is written against the REAL payload shapes this module surfaces, not against the
spec's assumptions. Run this module directly to inspect those shapes:

    python -m pipeline.collector instagram --limit 2

The actor IDs below are stable; their INPUT schemas are not — they vary by actor
version. If a run SUCCEEDS but returns an empty dataset, the input keys are the first
thing to check against the actor's page on apify.com.
"""

from __future__ import annotations

import argparse
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from apify_client import ApifyClient

from pipeline.config import Config, load_config

logger = logging.getLogger(__name__)

# plan.md §7
ACTOR_IDS = {
    "instagram": "apify/instagram-scraper",
    "tiktok": "clockworks/tiktok-scraper",  # wired in milestone M5
}

# Terminal Apify run states (plan.md §7).
_TERMINAL_OK = "SUCCEEDED"


def _client(cfg: Config) -> ApifyClient:
    # max_retries gives the client built-in exponential backoff on 429/5xx (plan.md §7).
    return ApifyClient(cfg.apify_token, max_retries=5)


def build_instagram_input(cfg: Config, results_limit: int | None = None) -> dict[str, Any]:
    """Build apify/instagram-scraper input from config.yaml.

    Hypothesis (confirm against real output in M2): the scraper accepts `directUrls`
    pointing at profile/hashtag pages plus `resultsType: "posts"` and `resultsLimit`.
    """
    ig = cfg.instagram
    limit = results_limit if results_limit is not None else int(ig.get("results_limit", 50))

    direct_urls: list[str] = []
    for handle in ig.get("profiles") or []:
        direct_urls.append(f"https://www.instagram.com/{str(handle).lstrip('@')}/")
    for tag in ig.get("hashtags") or []:
        direct_urls.append(f"https://www.instagram.com/explore/tags/{str(tag).lstrip('#')}/")

    run_input: dict[str, Any] = {
        "directUrls": direct_urls,
        "resultsType": "posts",
        "resultsLimit": limit,
        "addParentData": False,
    }
    # Best-effort recency filter (the digest applies the hard gate regardless).
    days_back = ig.get("days_back")
    if days_back:
        run_input["onlyPostsNewerThan"] = f"{int(days_back)} days"
    return run_input


def build_tiktok_input(cfg: Config, results_limit: int | None = None) -> dict[str, Any]:
    """Build clockworks/tiktok-scraper input from config.yaml.

    The scraper takes hashtags/profiles/searchQueries directly (no URL construction) plus
    resultsPerPage. Download flags are off — we only want metadata, not video files.
    """
    tt = cfg.tiktok
    limit = results_limit if results_limit is not None else int(tt.get("results_limit", 50))

    run_input: dict[str, Any] = {
        "resultsPerPage": limit,
        "shouldDownloadVideos": False,
        "shouldDownloadCovers": False,
        "shouldDownloadSubtitles": False,
        "shouldDownloadSlideshowImages": False,
    }
    hashtags = [str(h).lstrip("#") for h in (tt.get("hashtags") or [])]
    profiles = [str(p).lstrip("@") for p in (tt.get("profiles") or [])]
    searches = [str(s) for s in (tt.get("search_terms") or [])]
    if hashtags:
        run_input["hashtags"] = hashtags
    if profiles:
        run_input["profiles"] = profiles
    if searches:
        run_input["searchQueries"] = searches
    # NOTE: we deliberately do NOT set oldestPostDateUnified — it's a *charged* Apify
    # feature and is unreliable for hashtag scraping anyway. The digest's post-collection
    # gate on posted_at is the real (and free) guarantee against stale results.
    return run_input


def collect(
    platform: str,
    cfg: Config | None = None,
    results_limit: int | None = None,
) -> list[dict[str, Any]]:
    """Run one platform's actor to completion and return its raw dataset items.

    Args:
        platform: "instagram" (TikTok arrives in M5).
        cfg: loaded Config; loaded from disk if omitted.
        results_limit: override config's results_limit (use 2 during development).

    Raises:
        ValueError: unknown platform or no inputs configured.
        NotImplementedError: TikTok (until M5).
        RuntimeError: actor finished in a non-SUCCEEDED state.
    """
    cfg = cfg or load_config()
    if platform not in ACTOR_IDS:
        raise ValueError(f"Unknown platform {platform!r}; expected one of {sorted(ACTOR_IDS)}")

    if platform == "instagram":
        run_input = build_instagram_input(cfg, results_limit)
        if not run_input.get("directUrls"):
            raise ValueError(
                "No Instagram inputs configured. Add at least one entry under "
                "`instagram.hashtags` or `instagram.profiles` in config.yaml."
            )
    elif platform == "tiktok":
        run_input = build_tiktok_input(cfg, results_limit)
        if not any(run_input.get(k) for k in ("hashtags", "profiles", "searchQueries")):
            raise ValueError(
                "No TikTok inputs configured. Add at least one entry under "
                "`tiktok.hashtags`, `tiktok.profiles`, or `tiktok.search_terms` in config.yaml."
            )
    else:  # pragma: no cover - guarded by the ACTOR_IDS check above
        raise NotImplementedError(f"No input builder for platform {platform!r}")

    actor_id = ACTOR_IDS[platform]
    client = _client(cfg)
    limit_used = run_input.get("resultsLimit") or run_input.get("resultsPerPage")
    logger.info("Starting actor %s (limit=%s)", actor_id, limit_used)

    # .call() starts the run and blocks until it reaches a terminal state.
    run = client.actor(actor_id).call(run_input=run_input)
    if run is None:
        raise RuntimeError(f"Actor {actor_id} returned no run object")

    status = run.get("status")
    if status != _TERMINAL_OK:
        raise RuntimeError(f"Actor {actor_id} finished with status {status!r} (expected SUCCEEDED)")

    items = _fetch_items(client, run["defaultDatasetId"])
    logger.info("Fetched %d item(s) from dataset %s", len(items), run["defaultDatasetId"])
    return items


def collect_all(
    platforms: list[str],
    cfg: Config | None = None,
    results_limit: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Collect multiple platforms concurrently (plan.md §7).

    Each platform runs in its own thread (the actor .call() blocks). Resilience: if one
    platform's run fails, it's logged and yields an empty list — one bad run must not kill
    the job. Returns {platform: raw_items}.
    """
    cfg = cfg or load_config()
    results: dict[str, list[dict[str, Any]]] = {p: [] for p in platforms}
    with ThreadPoolExecutor(max_workers=max(1, len(platforms))) as ex:
        futures = {ex.submit(collect, p, cfg, results_limit): p for p in platforms}
        for fut in as_completed(futures):
            platform = futures[fut]
            try:
                results[platform] = fut.result()
            except Exception as exc:  # noqa: BLE001 - deliberately broad; isolate platform failures
                logger.error("Collection failed for %s: %s", platform, exc)
                results[platform] = []
    return results


def _fetch_items(client: ApifyClient, dataset_id: str, page_size: int = 100) -> list[dict[str, Any]]:
    """Page through a dataset with limit/offset until exhausted (plan.md §7)."""
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = client.dataset(dataset_id).list_items(limit=page_size, offset=offset)
        batch = page.items
        items.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return items


# --------------------------------------------------------------------------------------
# Inspection CLI — the M2 deliverable: surface the REAL field shapes.
# --------------------------------------------------------------------------------------

def _inspect(items: list[dict[str, Any]]) -> None:
    print(f"\n=== {len(items)} item(s) returned ===")
    if not items:
        print(
            "No items. A SUCCEEDED run with 0 items usually means the actor INPUT keys "
            "or the hashtag/profile are off. Check config.yaml and the actor's page."
        )
        return

    first = items[0]
    print("\nTop-level keys of item[0] (name: type):")
    for key in sorted(first.keys()):
        print(f"  {key}: {type(first[key]).__name__}")

    print("\nFull item[0] (JSON, truncated to 4000 chars) — use this to write normalize.py:")
    print(json.dumps(first, indent=2, default=str)[:4000])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Collect and inspect raw Apify dataset items.")
    parser.add_argument("platform", choices=sorted(ACTOR_IDS))
    parser.add_argument("--limit", type=int, default=2, help="results_limit (default: 2)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    items = collect(args.platform, cfg, results_limit=args.limit)
    _inspect(items)


if __name__ == "__main__":
    main()
