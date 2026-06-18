"""M5 verification (offline): cross-platform storage + collect_all resilience.

  - Normalize both fixtures, upsert into one DB, assert both platforms coexist and dedup
    holds across a re-run.
  - Patch collect() so TikTok "fails": collect_all must isolate the failure (TikTok -> [])
    while Instagram still returns — one bad run must not kill the job (plan.md §7).

    .venv/bin/python tests/check_m5.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pipeline.collector as collector_mod
from pipeline.config import Config
from pipeline.db import Post, count_posts, duplicate_keys, make_engine, upsert_posts
from pipeline.normalize import normalize_many
from sqlalchemy import select
from sqlalchemy.orm import Session

FIX = Path(__file__).parent / "fixtures"
IG_FIXTURE = FIX / "instagram_hashtag_sample.json"
TT_FIXTURE = FIX / "tiktok_hashtag_sample.json"

_FAKE_IG_ITEM = {
    "id": "ig1", "ownerUsername": "u", "timestamp": "2026-06-01T00:00:00.000Z",
    "caption": "hello #ai", "hashtags": ["ai"], "likesCount": 5, "commentsCount": 1,
}


def check_cross_platform_storage() -> None:
    ig = json.loads(IG_FIXTURE.read_text(encoding="utf-8"))
    tt = json.loads(TT_FIXTURE.read_text(encoding="utf-8"))
    total = len(ig) + len(tt)

    with tempfile.TemporaryDirectory() as tmp:
        engine = make_engine(f"sqlite:///{Path(tmp) / 'm5.db'}")
        rows = normalize_many("instagram", ig) + normalize_many("tiktok", tt)
        upsert_posts(rows, engine)

        assert count_posts(engine) == total, f"expected {total} rows, got {count_posts(engine)}"
        with Session(engine) as s:
            platforms = set(s.execute(select(Post.platform)).scalars().all())
        assert platforms == {"instagram", "tiktok"}, f"platforms = {platforms}"
        assert duplicate_keys(engine) == []
        print(f"OK: {total} rows across both platforms {platforms}, 0 duplicate keys")

        # Re-run -> dedup holds across platforms.
        upsert_posts(rows, engine)
        assert count_posts(engine) == total, "cross-platform re-run duplicated rows"
        assert duplicate_keys(engine) == []
        print(f"OK: re-run -> still {total} rows, dedup holds across platforms")


def check_collect_all_resilience() -> None:
    cfg = Config(apify_token="x", database_url="sqlite://", slack_webhook_url=None, raw={})

    def fake_collect(platform, cfg=None, results_limit=None):
        if platform == "tiktok":
            raise RuntimeError("simulated TikTok actor failure")
        return [dict(_FAKE_IG_ITEM)]

    original = collector_mod.collect
    collector_mod.collect = fake_collect
    try:
        result = collector_mod.collect_all(["instagram", "tiktok"], cfg=cfg)
    finally:
        collector_mod.collect = original

    assert result["instagram"], "Instagram should still return despite TikTok failing"
    assert result["tiktok"] == [], "TikTok failure should be isolated to an empty list"
    print("OK: collect_all isolated the TikTok failure; Instagram still collected")


def main() -> None:
    for f in (IG_FIXTURE, TT_FIXTURE):
        if not f.exists():
            raise SystemExit(f"Fixture not found: {f} (regenerate via pipeline.collector)")
    check_cross_platform_storage()
    check_collect_all_resilience()
    print("\nALL M5 CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
