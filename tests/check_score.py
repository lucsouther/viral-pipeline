"""M6 verification (offline): scoring surfaces outliers, handles nulls, filters relevance.

Uses the real fixtures: TikTok has clear outliers (e.g. freewater.io ~38x views/follower
vs bloombergbusiness ~0.09x) and Instagram has null views/followers.

    .venv/bin/python tests/check_score.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.config import Config
from pipeline.db import all_posts, count_posts, make_engine, top_posts, upsert_posts
from pipeline.normalize import normalize_many
from pipeline.score import DEFAULT_WEIGHTS, relevance, score_and_store, score_rows

FIX = Path(__file__).parent / "fixtures"
KEYWORDS = ["ai", "startup", "tech", "devops", "software", "coding", "saas", "engineering"]

CFG = Config(
    apify_token="x", database_url="sqlite://", slack_webhook_url=None,
    raw={
        "niche_keywords": KEYWORDS,
        "scoring": {
            "weights": DEFAULT_WEIGHTS, "half_life_hours": 48,
            "min_relevance": 0.0, "normalization": "minmax",
        },
    },
)


def _load(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def check_relevance_unit() -> None:
    assert relevance("a post about #ai and #startup", ["ai"], KEYWORDS) > 0
    assert relevance("totally unrelated cooking content", ["recipe"], KEYWORDS) == 0.0
    assert relevance("anything", ["ai"], []) == 0.0          # no keywords -> 0
    # camelCase hashtag split: "AIStartup" should match "ai" and "startup".
    r = relevance(None, ["AIStartup"], ["ai", "startup", "tech", "devops"])
    assert r == 0.5, r
    print("OK: relevance() — matches, non-matches, empty-keywords, camelCase split")


def check_outlier_ranking() -> None:
    ig = normalize_many("instagram", _load("instagram_hashtag_sample.json"))
    tt = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))
    rows = ig + tt
    scores = score_rows(rows, CFG.scoring, CFG.niche_keywords)

    handle = {(r["platform"], r["post_id"]): r["author_handle"] for r in rows}
    by_handle = {handle[(s["platform"], s["post_id"])]: s for s in scores}

    outlier = by_handle["freewater.io"]["composite_score"]
    outlier2 = by_handle["haley_pavone"]["composite_score"]
    big_acct = by_handle["bloombergbusiness"]["composite_score"]
    assert outlier > big_acct, f"outlier {outlier} !> big-account {big_acct}"
    assert outlier2 > big_acct, f"outlier2 {outlier2} !> big-account {big_acct}"
    print(f"OK: outliers rank above big account "
          f"(freewater={outlier:.3f}, haley={outlier2:.3f} > bloomberg={big_acct:.3f})")

    # IG posts (null views/followers) must score without crashing; vpf stored as None.
    ig_scores = [s for s in scores if s["platform"] == "instagram"]
    assert all(isinstance(s["composite_score"], float) for s in ig_scores)
    assert all(s["views_per_follower"] is None for s in ig_scores), "IG vpf should be None (no views)"
    print(f"OK: {len(ig_scores)} Instagram posts (null views) scored without crash; vpf=None")


def check_single_row_batch() -> None:
    one = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))[:1]
    scores = score_rows(one, CFG.scoring, CFG.niche_keywords)
    assert len(scores) == 1 and isinstance(scores[0]["composite_score"], float)
    print("OK: single-row batch — no div-by-zero, composite is a float")


def check_db_integration() -> None:
    ig = normalize_many("instagram", _load("instagram_hashtag_sample.json"))
    tt = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_engine(f"sqlite:///{Path(tmp) / 'score.db'}")
        upsert_posts(ig + tt, engine)
        score_and_store(engine, CFG)

        top = top_posts(engine, top_n=50, min_relevance=0.0)
        assert len(top) == count_posts(engine), "all rows should be scored"
        composites = [r["composite_score"] for r in top]
        assert composites == sorted(composites, reverse=True), "top_posts not ordered by score desc"
        assert top[0]["author_handle"] in {"freewater.io", "haley_pavone"}, top[0]["author_handle"]
        print(f"OK: top_posts ordered; #1 is the outlier {top[0]['author_handle']!r} "
              f"(score={top[0]['composite_score']:.3f}, vpf={top[0]['views_per_follower']})")

        # Relevance threshold actually filters.
        strict = top_posts(engine, top_n=50, min_relevance=0.25)
        assert len(strict) <= len(top)
        assert all((r["relevance"] or 0) >= 0.25 for r in strict)
        print(f"OK: min_relevance filter — {len(top)} rows -> {len(strict)} at relevance≥0.25")


def main() -> None:
    for name in ("instagram_hashtag_sample.json", "tiktok_hashtag_sample.json"):
        if not (FIX / name).exists():
            raise SystemExit(f"Fixture not found: {FIX / name}")
    check_relevance_unit()
    check_outlier_ranking()
    check_single_row_batch()
    check_db_integration()
    print("\nALL M6 CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
