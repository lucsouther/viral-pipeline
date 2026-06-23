"""Digest verification (offline): SPLIT per-platform digests (TikTok + Instagram), success
floor + relevance gate drop bad picks, hook-led CSV/HTML, two compact Slack messages (one
per platform, unfurling disabled). Fixed `now`.

    .venv/bin/python tests/check_digest.py
"""

from __future__ import annotations

import csv
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pipeline.digest as digest_mod
from pipeline.config import Config
from pipeline.db import make_engine, top_posts, upsert_posts
from pipeline.digest import _display_row, build_digest, slack_message
from pipeline.normalize import normalize_many
from pipeline.score import DEFAULT_WEIGHTS, score_and_store

FIX = Path(__file__).parent / "fixtures"
KEYWORDS = ["ai", "startup", "tech", "devops", "software", "coding", "saas", "engineering"]
NOW = datetime(2026, 6, 18, tzinfo=timezone.utc)
WINDOW = 14


def _load(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _row(post_id, platform, days_old, likes, comments, shares, saves, views, followers, caption, hashtags):
    return {
        "platform": platform, "post_id": post_id, "url": f"https://x/{post_id}",
        "author_handle": post_id, "author_followers": followers,
        "caption": caption, "hashtags": list(hashtags),
        "sound_id": None, "sound_name": None, "duration_sec": None,
        "posted_at": NOW - timedelta(days=days_old), "scraped_at": NOW,
        "views": views, "likes": likes, "comments": comments, "shares": shares, "saves": saves,
        "raw": {"synthetic": True},
    }


SYNTHETIC = [
    # IG bot: 0 engagement, no views, lots of relevant tags -> fails success floor
    _row("bot_dead", "instagram", 2, 0, 0, 0, 0, None, None,
         "ai startup saas coding devops", ["ai", "startup", "saas", "coding", "devops"]),
    # TikTok off-topic: real engagement but ONE incidental keyword -> fails 2-match gate
    _row("offtopic_lambo", "tiktok", 2, 5_000, 200, 300, 400, 80_000, 50_000,
         "living my best life with the pup", ["startup"]),
    # TikTok legit: real engagement + clearly on-topic -> should appear in the TikTok digest
    _row("good_tt", "tiktok", 2, 40_000, 1_500, 3_000, 6_000, 900_000, 120_000,
         "how i built my saas startup with ai coding tools", ["saas", "startup", "ai", "coding"]),
    # IG legit: strong likes/comments (no views) + on-topic -> should appear in the IG digest
    _row("good_ig", "instagram", 2, 5_000, 300, 0, 0, None, None,
         "how i built my saas startup with ai", ["saas", "startup", "ai"]),
]


def _cfg(out_dir: Path, slack: str | None = None) -> Config:
    return Config(
        apify_token="x", database_url="sqlite://", slack_webhook_url=slack,
        raw={
            "niche_keywords": KEYWORDS,
            "scoring": {"weights": DEFAULT_WEIGHTS, "half_life_hours": 48,
                        "min_relevance": 0.1, "min_keyword_matches": 2,
                        "min_engagement": 50, "min_views": 1000, "normalization": "minmax"},
            "digest": {"top_n": 20, "slack_top_n": 5, "window_days": WINDOW,
                       "sleeper_count": 3, "sleeper_min_reach": 10, "output_dir": str(out_dir)},
        },
    )


def main() -> None:
    ig = normalize_many("instagram", _load("instagram_hashtag_sample.json"))
    tt = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))

    with tempfile.TemporaryDirectory() as tmp:
        cfg = _cfg(Path(tmp) / "out")
        engine = make_engine(f"sqlite:///{Path(tmp) / 'digest.db'}")
        upsert_posts(ig + tt + SYNTHETIC, engine)
        score_and_store(engine, cfg, now=NOW)

        summary = build_digest(engine, cfg, now=NOW)
        plats = summary["platforms"]
        assert set(plats) == {"tiktok", "instagram"}, f"expected both platforms, got {set(plats)}"
        assert plats["tiktok"]["rows"] > 0 and plats["instagram"]["rows"] > 0
        print(f"OK: split into 2 digests — TikTok {plats['tiktok']['rows']} rec", end="")
        print(f", Instagram {plats['instagram']['rows']} rec")

        # Each per-platform CSV contains only its platform, the legit pick, and not the junk.
        tt_rows = list(csv.DictReader(Path(plats["tiktok"]["csv"]).open(encoding="utf-8")))
        ig_rows = list(csv.DictReader(Path(plats["instagram"]["csv"]).open(encoding="utf-8")))
        tt_h, ig_h = {r["handle"] for r in tt_rows}, {r["handle"] for r in ig_rows}
        assert all(r["platform"] == "tiktok" for r in tt_rows), "TikTok CSV has non-TikTok rows"
        assert all(r["platform"] == "instagram" for r in ig_rows), "IG CSV has non-IG rows"
        assert "good_tt" in tt_h and "offtopic_lambo" not in tt_h, "TikTok: gate failed"
        assert "good_ig" in ig_h and "bot_dead" not in ig_h, "Instagram: floor failed"
        print("OK: per-platform CSVs — bot post & off-topic dropped, legit picks kept, no cross-platform bleed")

        # Surviving picks clear the floors + are recent; engagement shown.
        for r in tt_rows + ig_rows:
            assert int(r["engagement"]) >= 50 or (r["views"] and int(r["views"]) >= 1000)
            assert int(r["age_days"]) <= WINDOW
            assert "hook" in r and "engagement" in r
        print(f"OK: all picks clear success floor, ≤{WINDOW}d, engagement column present")

        # HTML per platform: titled, escaped, sleeper section.
        tt_html = Path(plats["tiktok"]["html"]).read_text(encoding="utf-8")
        assert "TikTok" in tt_html and "Sleeper picks" in tt_html and "<script>" not in tt_html
        print("OK: per-platform HTML titled + escaped + sleeper section")

        # Slack message shape (built directly): single-platform, hook+engagement-forward.
        disp = [_display_row(r, i + 1, NOW) for i, r in enumerate(
            top_posts(engine, top_n=20, posted_within_days=WINDOW, min_relevance=0.25,
                      min_engagement=50, min_views=1000, platform="tiktok", now=NOW))]
        msg = slack_message(disp, slack_top_n=5, total=len(disp), window_days=WINDOW,
                            title="TikTok — most viral", emoji="🎵")
        assert "🎵" in msg and "TikTok" in msg and "🪝" in msg and "👍" in msg
        pick_lines = [ln for ln in msg.splitlines() if ln[:2].strip().rstrip(".").isdigit()]
        assert len(pick_lines) == min(5, len(disp)), "expected one line per pick"
        print(f"OK: Slack message hook+engagement-forward, single-platform ({len(pick_lines)} picks)")

        # TWO Slack messages posted (one per platform), unfurling disabled on both.
        posts: list[dict] = []

        class _Resp:
            def raise_for_status(self):
                return None

        def _fake_post(url, json=None, timeout=None):
            posts.append(json or {})
            return _Resp()

        orig_post = digest_mod.requests.post
        digest_mod.requests.post = _fake_post
        try:
            s2 = build_digest(engine, _cfg(Path(tmp) / "out", slack="https://hooks.slack.com/services/T/B/x"), now=NOW)
        finally:
            digest_mod.requests.post = orig_post
        assert s2["platforms"]["tiktok"]["slack_posted"] and s2["platforms"]["instagram"]["slack_posted"]
        assert len(posts) == 2, f"expected one Slack message per platform, got {len(posts)}"
        texts = " ||| ".join(p["text"] for p in posts)
        assert "TikTok" in texts and "Instagram" in texts, "both platform titles should appear"
        assert all(p["unfurl_links"] is False and p["unfurl_media"] is False for p in posts)
        print("OK: TWO separate Slack messages (TikTok + Instagram), unfurling disabled on both")

        empty = build_digest(make_engine(f"sqlite:///{Path(tmp) / 'empty.db'}"), cfg, now=NOW)
        assert all(p["rows"] == 0 for p in empty["platforms"].values())
        assert Path(empty["platforms"]["tiktok"]["csv"]).exists()
        print("OK: empty digest writes per-platform files without crashing")

    print("\nALL DIGEST CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
