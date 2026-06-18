"""M3 verification (offline): prove normalize_instagram honors the unified-schema contract.

Runs against the real captured fixture plus synthetic cases the real batch didn't exercise
(a Reel with views/duration/music, and an item with deliberately missing fields).

    .venv/bin/python tests/check_normalize.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Make the project root importable when this file is run directly (python tests/...).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.normalize import SCHEMA_FIELDS, normalize, normalize_many

FIXTURE = Path(__file__).parent / "fixtures" / "instagram_hashtag_sample.json"
TIKTOK_FIXTURE = Path(__file__).parent / "fixtures" / "tiktok_hashtag_sample.json"

# A synthetic Reel exercises the video paths absent from the real (image-only) batch.
SYNTHETIC_REEL = {
    "id": "999",
    "shortCode": "ABC123",
    "url": "https://www.instagram.com/reel/ABC123/",
    "ownerUsername": "creator",
    "caption": "best #latteart tips #coffee",
    "hashtags": ["latteart", "coffee"],
    "timestamp": "2026-06-15T10:00:00.000Z",
    "likesCount": 1200,
    "commentsCount": 45,
    "videoPlayCount": 250000,
    "videoDuration": 14.5,
    "musicInfo": {
        "audio_canonical_id": "555",
        "music_info": {"music_asset_info": {"display_artist": "DJ X", "title": "Track Y"}},
    },
}

# Deliberately sparse: only an id. Everything else must degrade to None, no crash.
SYNTHETIC_SPARSE = {"id": "1"}


def _check_row(row: dict, label: str, expected_platform: str = "instagram") -> None:
    # 1. Exactly the schema fields, every key present.
    assert set(row) == set(SCHEMA_FIELDS), f"{label}: key mismatch {set(row) ^ set(SCHEMA_FIELDS)}"
    # 2. Platform tag.
    assert row["platform"] == expected_platform, f"{label}: bad platform {row['platform']!r}"
    # 3. hashtags is always a list.
    assert isinstance(row["hashtags"], list), f"{label}: hashtags not a list"
    # 4. Timestamps tz-aware UTC (or None).
    for k in ("posted_at", "scraped_at"):
        dt = row[k]
        if dt is not None:
            assert isinstance(dt, datetime) and dt.tzinfo is not None, f"{label}: {k} not tz-aware"
            assert dt.utcoffset() == timezone.utc.utcoffset(None), f"{label}: {k} not UTC"
    # scraped_at is always set.
    assert row["scraped_at"] is not None, f"{label}: scraped_at missing"
    # 5. raw round-trips the original object.
    assert row["raw"] is not None, f"{label}: raw not preserved"


def main() -> None:
    if not FIXTURE.exists():
        raise SystemExit(
            f"Fixture not found: {FIXTURE}\n"
            "Regenerate it from a live run, e.g.:\n"
            "  .venv/bin/python -m pipeline.collector instagram --limit 2\n"
            "then dump the dataset to that path."
        )

    real = json.loads(FIXTURE.read_text(encoding="utf-8"))
    print(f"Loaded {len(real)} real fixture items.")

    rows = normalize_many("instagram", real)
    for i, row in enumerate(rows):
        _check_row(row, f"real[{i}]")
    print(f"OK: {len(rows)} real items normalized & schema-valid.")

    # Synthetic Reel — the video/music/duration paths.
    reel = normalize("instagram", SYNTHETIC_REEL)
    _check_row(reel, "reel")
    assert reel["views"] == 250000, reel["views"]
    assert reel["duration_sec"] == 14.5, reel["duration_sec"]
    assert reel["sound_id"] == "555", reel["sound_id"]
    assert reel["sound_name"] == "DJ X - Track Y", reel["sound_name"]
    assert reel["post_id"] == "999"
    assert reel["posted_at"].year == 2026
    print("OK: synthetic Reel — views/duration/sound mapped correctly.")

    # Sparse item — graceful nulls, no crash.
    sparse = normalize("instagram", SYNTHETIC_SPARSE)
    _check_row(sparse, "sparse")
    assert sparse["views"] is None and sparse["author_followers"] is None
    assert sparse["likes"] is None and sparse["posted_at"] is None
    assert sparse["hashtags"] == []
    print("OK: sparse item — missing fields degraded to None, no crash.")

    # --- TikTok (M5) ---
    if TIKTOK_FIXTURE.exists():
        tt = json.loads(TIKTOK_FIXTURE.read_text(encoding="utf-8"))
        tt_rows = normalize_many("tiktok", tt)
        for i, row in enumerate(tt_rows):
            _check_row(row, f"tiktok[{i}]", expected_platform="tiktok")
        # TikTok provides views, followers, hashtags, duration — assert they actually land.
        assert all(r["platform"] == "tiktok" for r in tt_rows)
        assert any(r["views"] is not None for r in tt_rows), "no TikTok views mapped"
        assert any(r["author_followers"] is not None for r in tt_rows), "no TikTok followers mapped"
        assert all(isinstance(r["hashtags"], list) for r in tt_rows)
        assert all(all(isinstance(h, str) for h in r["hashtags"]) for r in tt_rows), "hashtags not strings"
        assert any(r["saves"] is not None for r in tt_rows), "no TikTok saves (collectCount) mapped"
        print(f"OK: {len(tt_rows)} TikTok items normalized — views/followers/saves/hashtags mapped.")
        tt_sample = {k: v for k, v in tt_rows[0].items() if k != "raw"}
        print("Sample normalized TikTok row (raw omitted):")
        print(json.dumps(tt_sample, indent=2, default=str))
    else:
        print(f"SKIP: TikTok fixture not found at {TIKTOK_FIXTURE}")

    # Show a normalized real Instagram row (minus bulky raw) so the mapping is eyeball-able.
    sample = {k: v for k, v in rows[0].items() if k != "raw"}
    print("\nSample normalized Instagram row (raw omitted):")
    print(json.dumps(sample, indent=2, default=str))

    print("\nALL NORMALIZE CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
