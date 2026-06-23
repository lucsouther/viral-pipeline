"""Scoring verification (offline): composite = virality × relevance, time-normalized reach,
recency gate, sleeper lane. Anchored to a fixed `now` so it stays deterministic over time.

    .venv/bin/python tests/check_score.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.config import Config
from pipeline.db import count_posts, make_engine, sleeper_posts, top_posts, upsert_posts
from pipeline.normalize import normalize_many
from pipeline.score import DEFAULT_WEIGHTS, relevance, score_and_store, score_rows

FIX = Path(__file__).parent / "fixtures"
KEYWORDS = ["ai", "startup", "tech", "devops", "software", "coding", "saas", "engineering"]
NOW = datetime(2026, 6, 18, tzinfo=timezone.utc)

CFG = Config(
    apify_token="x", database_url="sqlite://", slack_webhook_url=None,
    raw={
        "niche_keywords": KEYWORDS,
        "scoring": {"weights": DEFAULT_WEIGHTS, "half_life_hours": 48,
                    "min_relevance": 0.0, "normalization": "minmax"},
    },
)


def _load(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _post(post_id, days_old, views, followers, likes=0, comments=0, shares=0, saves=0,
          caption="ai startup tips", hashtags=("ai", "startup")):
    return {
        "platform": "tiktok", "post_id": post_id, "author_handle": post_id,
        "caption": caption, "hashtags": list(hashtags),
        "views": views, "author_followers": followers,
        "likes": likes, "comments": comments, "shares": shares, "saves": saves,
        "posted_at": NOW - timedelta(days=days_old), "scraped_at": NOW,
        "sound_name": None, "url": f"https://x/{post_id}",
    }


def _by_id(scores):
    return {s["post_id"]: s for s in scores}


def check_relevance_unit() -> None:
    assert relevance("a post about #ai and #startup", ["ai"], KEYWORDS) > 0
    assert relevance("totally unrelated cooking content", ["recipe"], KEYWORDS) == 0.0
    assert relevance("anything", ["ai"], []) == 0.0
    assert relevance(None, ["AIStartup"], ["ai", "startup", "tech", "devops"]) == 0.5
    print("OK: relevance() — matches, non-matches, empty-keywords, camelCase split")


def check_recent_beats_old() -> None:
    recent = _post("recent", days_old=3, views=500_000, followers=10_000,
                   likes=20_000, comments=2_000, shares=8_000, saves=12_000)   # vpf 50, reach 16.7/day
    old_hit = _post("old", days_old=400, views=60_000_000, followers=1_000_000,
                    likes=2_000_000, comments=50_000, shares=100_000, saves=300_000)  # vpf 60, reach 0.15/day
    big = _post("big", days_old=3, views=100_000, followers=2_000_000,
                likes=3_000, comments=200, shares=300, saves=500)              # vpf 0.05
    s = _by_id(score_rows([recent, old_hit, big], CFG.scoring, KEYWORDS, now=NOW))
    assert s["recent"]["composite_score"] > s["old"]["composite_score"], "recent must beat old all-time hit"
    assert s["recent"]["composite_score"] > s["big"]["composite_score"], "recent must beat big-account post"
    assert s["recent"]["reach_rate"] > s["old"]["reach_rate"], "reach_rate should be time-normalized"
    assert s["old"]["views_per_follower"] > s["recent"]["views_per_follower"], "old has higher LIFETIME ratio"
    print(f"OK: time-normalized metric — recent {s['recent']['composite_score']:.3f} "
          f"> old {s['old']['composite_score']:.3f} (despite old's higher lifetime v/f)")


def check_relevance_multiplier_and_dead() -> None:
    """relevance multiplies the score; a zero-engagement post scores 0 no matter how relevant."""
    on = _post("ontopic", days_old=2, views=100_000, followers=10_000,
               likes=5_000, comments=500, shares=1_000, saves=2_000,
               caption="ai startup saas coding tips", hashtags=["ai", "startup", "saas", "coding"])  # rel 0.5
    off = _post("offtopic", days_old=2, views=100_000, followers=10_000,
                likes=5_000, comments=500, shares=1_000, saves=2_000,
                caption="living my best life", hashtags=["startup"])  # rel 0.125
    dead = _post("dead", days_old=2, views=0, followers=10_000,
                 likes=0, comments=0, shares=0, saves=0,
                 caption="ai startup saas", hashtags=["ai", "startup", "saas"])  # rel 0.375, 0 engagement
    s = _by_id(score_rows([on, off, dead], CFG.scoring, KEYWORDS, now=NOW))
    assert s["ontopic"]["composite_score"] > s["offtopic"]["composite_score"], \
        "on-topic must outrank off-topic at equal performance (relevance multiplier)"
    assert s["dead"]["composite_score"] == 0.0, \
        f"zero-engagement post must score 0 regardless of relevance, got {s['dead']['composite_score']}"
    print("OK: relevance multiplies (on-topic > off-topic); 0-engagement post scores exactly 0")


def check_signals_and_nulls() -> None:
    tt = score_rows(normalize_many("tiktok", _load("tiktok_hashtag_sample.json")),
                    CFG.scoring, KEYWORDS, now=NOW)
    for sig in ("reach_rate", "shareability", "engagement_rate", "velocity"):
        assert any(s[sig] is not None for s in tt), f"TikTok should populate {sig}"
    ig = score_rows(normalize_many("instagram", _load("instagram_hashtag_sample.json")),
                    CFG.scoring, KEYWORDS, now=NOW)
    assert all(s["views_per_follower"] is None for s in ig), "IG has no followers"
    assert all(s["reach_rate"] is None and s["shareability"] is None for s in ig), "IG has no views"
    assert all(isinstance(s["composite_score"], float) for s in ig), "IG must still score (velocity-only)"
    print("OK: all signals compute on TikTok; IG scores on velocity-only (reach/share null→ignored)")


def check_single_row_batch() -> None:
    one = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))[:1]
    scores = score_rows(one, CFG.scoring, KEYWORDS, now=NOW)
    assert len(scores) == 1 and isinstance(scores[0]["composite_score"], float)
    print("OK: single-row batch — no div-by-zero, composite is a float")


def check_gate_and_sleeper() -> None:
    ig = normalize_many("instagram", _load("instagram_hashtag_sample.json"))
    tt = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_engine(f"sqlite:///{Path(tmp) / 'score.db'}")
        upsert_posts(ig + tt, engine)
        score_and_store(engine, CFG, now=NOW)

        main = top_posts(engine, top_n=50, posted_within_days=14, min_relevance=0.0, now=NOW)
        assert main, "main list should not be empty (recent posts qualify)"
        assert all((NOW - r["posted_at"]).days <= 14 for r in main), "stale post in main list"
        assert {"freewater.io", "haley_pavone"}.isdisjoint({r["author_handle"] for r in main}), "2022 leaked"
        comps = [r["composite_score"] for r in main]
        assert comps == sorted(comps, reverse=True), "main not ordered by composite desc"
        print(f"OK: recency gate — {len(main)} recent posts, none >14d, 2022 posts excluded")

        sleepers = sleeper_posts(engine, older_than_days=14, limit=3, min_reach=10.0, now=NOW)
        assert {r["author_handle"] for r in sleepers} & {"freewater.io", "haley_pavone"}, "sleeper missing standouts"
        assert len(top_posts(engine, top_n=99, now=NOW)) == count_posts(engine), "all rows scored"
        print(f"OK: sleeper lane — older standouts {sorted({r['author_handle'] for r in sleepers})}")


def main() -> None:
    for name in ("instagram_hashtag_sample.json", "tiktok_hashtag_sample.json"):
        if not (FIX / name).exists():
            raise SystemExit(f"Fixture not found: {FIX / name}")
    check_relevance_unit()
    check_recent_beats_old()
    check_relevance_multiplier_and_dead()
    check_signals_and_nulls()
    check_single_row_batch()
    check_gate_and_sleeper()
    print("\nALL SCORING CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
