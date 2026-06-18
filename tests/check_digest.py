"""M7 verification (offline): CSV + HTML digest from scored DB; Slack stays gated off.

    .venv/bin/python tests/check_digest.py
"""

from __future__ import annotations

import csv
import json
import sys
import tempfile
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


def _load(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def main() -> None:
    ig = normalize_many("instagram", _load("instagram_hashtag_sample.json"))
    tt = normalize_many("tiktok", _load("tiktok_hashtag_sample.json"))

    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "out"
        cfg = Config(
            apify_token="x", database_url="sqlite://", slack_webhook_url=None,  # Slack OFF
            raw={
                "niche_keywords": KEYWORDS,
                "scoring": {"weights": DEFAULT_WEIGHTS, "half_life_hours": 48,
                            "min_relevance": 0.0, "normalization": "minmax"},
                "digest": {"top_n": 10, "output_dir": str(out_dir)},
            },
        )
        engine = make_engine(f"sqlite:///{Path(tmp) / 'digest.db'}")
        upsert_posts(ig + tt, engine)
        score_and_store(engine, cfg)

        summary = build_digest(engine, cfg)

        # Files exist and are non-empty.
        csv_path, html_path = Path(summary["csv"]), Path(summary["html"])
        assert csv_path.exists() and csv_path.stat().st_size > 0, "CSV missing/empty"
        assert html_path.exists() and html_path.stat().st_size > 0, "HTML missing/empty"
        assert summary["slack_posted"] is False, "Slack should be off with no webhook"
        assert summary["rows"] == 10, f"expected top_n=10 rows, got {summary['rows']}"
        print(f"OK: wrote CSV + HTML ({summary['rows']} rows), Slack gated off")

        # CSV is ordered by score desc and capped at top_n.
        with csv_path.open(encoding="utf-8") as fh:
            reader = list(csv.DictReader(fh))
        assert len(reader) == 10, f"CSV row count {len(reader)}"
        scores = [float(r["score"]) for r in reader]
        assert scores == sorted(scores, reverse=True), "CSV not ordered by score desc"
        assert reader[0]["handle"] in {"freewater.io", "haley_pavone"}, reader[0]["handle"]
        print(f"OK: CSV ordered by score; #1 = {reader[0]['handle']} (score {reader[0]['score']})")

        # HTML is escaped and references the top handle + a link.
        html_text = html_path.read_text(encoding="utf-8")
        assert reader[0]["handle"] in html_text, "top handle missing from HTML"
        assert "<a href=" in html_text, "no links in HTML"
        assert "<script>" not in html_text, "unescaped content in HTML"
        print("OK: HTML contains ranked table with links, content escaped")

        # --- Compact Slack message (no real post) ---
        scored = top_posts(engine, top_n=20, min_relevance=0.0)
        disp = [_display_row(r, i + 1) for i, r in enumerate(scored)]
        msg = slack_message(disp, slack_top_n=5, total=len(disp))
        item_lines = [ln for ln in msg.splitlines() if ln and ln[0].isdigit()]
        assert len(item_lines) == 5, f"expected 5 item lines, got {len(item_lines)}"
        assert "top 5 of" in msg and "and" in msg, "missing header/footer summary"
        assert len(msg) < 700, f"slack message too big: {len(msg)} chars"
        print(f"OK: compact Slack message — 5 item lines, {len(msg)} chars (full report stays in files)")

        # Slack POST disables link unfurling (the thing that bloats messages). Mock requests.
        captured = {}

        class _Resp:
            def raise_for_status(self):  # noqa: D401
                return None

        def _fake_post(url, json=None, timeout=None):
            captured.update(json or {})
            return _Resp()

        orig_post = digest_mod.requests.post
        digest_mod.requests.post = _fake_post
        slack_cfg = Config(
            apify_token="x", database_url="sqlite://",
            slack_webhook_url="https://hooks.slack.com/services/T/B/x",
            raw=cfg.raw,
        )
        try:
            summary_slack = build_digest(engine, slack_cfg)
        finally:
            digest_mod.requests.post = orig_post
        assert summary_slack["slack_posted"] is True
        assert captured.get("unfurl_links") is False and captured.get("unfurl_media") is False
        print("OK: Slack POST sent with unfurl_links/unfurl_media disabled")

        # Empty digest must not crash (validates M8's empty-collection path).
        empty_engine = make_engine(f"sqlite:///{Path(tmp) / 'empty.db'}")
        empty = build_digest(empty_engine, cfg)
        assert empty["rows"] == 0 and Path(empty["csv"]).exists()
        print("OK: empty digest writes files without crashing")

    print("\nALL M7 CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
