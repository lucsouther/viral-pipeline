"""M4 verification (offline): upsert/dedup on (platform, post_id) + UTC round-trip.

Uses a throwaway temp SQLite file so it never touches your real viral.db.

    .venv/bin/python tests/check_db.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.db import Post, count_posts, duplicate_keys, make_engine, upsert_posts
from pipeline.normalize import normalize_many
from sqlalchemy import select
from sqlalchemy.orm import Session

FIXTURE = Path(__file__).parent / "fixtures" / "instagram_hashtag_sample.json"
FIXED_SCRAPED_AT = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def main() -> None:
    if not FIXTURE.exists():
        raise SystemExit(f"Fixture not found: {FIXTURE} (regenerate via pipeline.collector)")
    real = json.loads(FIXTURE.read_text(encoding="utf-8"))
    n_items = len(real)

    with tempfile.TemporaryDirectory() as tmp:
        engine = make_engine(f"sqlite:///{Path(tmp) / 'test.db'}")

        # --- First ingest ---
        rows1 = normalize_many("instagram", real)
        upsert_posts(rows1, engine)
        assert count_posts(engine) == n_items, "first ingest row count"
        print(f"OK: first ingest -> {count_posts(engine)} rows")

        # Capture posted_at of one post to test UTC round-trip later.
        key = (rows1[0]["post_id"],)
        original_posted_at = rows1[0]["posted_at"]  # tz-aware UTC

        # --- Second ingest of the SAME items, with a distinct, fixed scraped_at ---
        rows2 = normalize_many("instagram", real)
        for r in rows2:
            r["scraped_at"] = FIXED_SCRAPED_AT
        upsert_posts(rows2, engine)

        # Dedup: still n_items rows, no duplicate keys.
        assert count_posts(engine) == n_items, f"re-run duplicated rows: {count_posts(engine)}"
        assert duplicate_keys(engine) == [], f"duplicate keys found: {duplicate_keys(engine)}"
        print(f"OK: re-ingest -> still {count_posts(engine)} rows, 0 duplicate keys (UPDATE not INSERT)")

        # Refresh: scraped_at now equals the fixed second value (proves UPDATE happened).
        with Session(engine) as s:
            post = s.execute(select(Post).where(Post.post_id == rows2[0]["post_id"])).scalar_one()
            stored_scraped = post.scraped_at.replace(tzinfo=timezone.utc)
            assert stored_scraped == FIXED_SCRAPED_AT, f"scraped_at not refreshed: {stored_scraped}"
            print(f"OK: scraped_at refreshed to {stored_scraped.isoformat()}")

            # UTC round-trip: stored posted_at (naive) re-attached to UTC == original.
            stored_posted = post.posted_at.replace(tzinfo=timezone.utc)
            assert stored_posted == original_posted_at, (
                f"UTC round-trip failed: {stored_posted} != {original_posted_at}"
            )
            print(f"OK: posted_at UTC round-trip intact ({stored_posted.isoformat()})")

            # raw JSON survived the round-trip.
            assert isinstance(post.raw, dict) and post.raw.get("id"), "raw JSON not preserved"
            assert isinstance(post.hashtags, list), "hashtags JSON not a list"
            print("OK: raw + hashtags JSON round-trip intact")

    print("\nALL M4 CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
