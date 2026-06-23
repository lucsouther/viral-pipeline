"""M8 verification (offline): full run.py chain with collect_all patched to fixtures.

Proves the orchestration order is correct and dedup holds across a full re-run, without
spending Apify credits. A separate live `python run.py --limit 2` exercises the real path.

    .venv/bin/python tests/check_run.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run as run_mod
from pipeline.config import Config
from pipeline.db import count_posts, make_engine
from pipeline.score import DEFAULT_WEIGHTS

FIX = Path(__file__).parent / "fixtures"
KEYWORDS = ["ai", "startup", "tech", "devops", "software", "coding", "saas", "engineering"]
NOW = datetime(2026, 6, 18, tzinfo=timezone.utc)


def _raw(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _make_cfg(out_dir: Path) -> Config:
    return Config(
        apify_token="x", database_url="sqlite://", slack_webhook_url=None,
        raw={
            "niche_keywords": KEYWORDS,
            "scoring": {"weights": DEFAULT_WEIGHTS, "half_life_hours": 48,
                        "min_relevance": 0.0, "normalization": "minmax"},
            "digest": {"top_n": 20, "window_days": 14, "sleeper_count": 3,
                       "sleeper_min_reach": 10, "output_dir": str(out_dir)},
        },
    )


def main() -> None:
    ig_raw, tt_raw = _raw("instagram_hashtag_sample.json"), _raw("tiktok_hashtag_sample.json")
    total = len(ig_raw) + len(tt_raw)
    original = run_mod.collect_all
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp) / "out")
            engine = make_engine(f"sqlite:///{Path(tmp) / 'run.db'}")

            run_mod.collect_all = lambda platforms, c=None, results_limit=None: {
                "instagram": ig_raw, "tiktok": tt_raw,
            }
            summary = run_mod.run(cfg=cfg, engine=engine, now=NOW)
            assert summary["collected"] == total, summary
            assert summary["stored"] == total, summary
            assert summary["scored"] == total, summary           # scoring covers ALL rows
            # digest is split per platform + recency-gated (a recent subset), plus sleepers
            plats = summary["digest"]["platforms"]
            assert set(plats) == {"tiktok", "instagram"}, plats
            recent = sum(p["rows"] for p in plats.values())
            sleeper = sum(p["sleepers"] for p in plats.values())
            assert 0 < recent <= total, plats
            assert sleeper > 0, "expected older standouts in sleeper lane"
            assert Path(plats["tiktok"]["csv"]).exists() and Path(plats["instagram"]["csv"]).exists()
            print(f"OK: full chain ran — collected={summary['collected']} "
                  f"stored={summary['stored']} scored={summary['scored']} "
                  f"digest_recent={recent} sleeper={sleeper} (split: "
                  f"tt={plats['tiktok']['rows']}, ig={plats['instagram']['rows']})")

            # Re-run: dedup holds end-to-end (row count stable).
            run_mod.run(cfg=cfg, engine=engine, now=NOW)
            assert count_posts(engine) == total, f"re-run duplicated rows: {count_posts(engine)}"
            print(f"OK: full re-run -> DB still {count_posts(engine)} rows (dedup holds end-to-end)")

            # Empty collection -> clean exit, no crash.
            run_mod.collect_all = lambda platforms, c=None, results_limit=None: {
                "instagram": [], "tiktok": [],
            }
            empty = run_mod.run(cfg=cfg, engine=engine)
            assert empty["collected"] == 0 and empty["digest"] is None
            print("OK: empty collection -> clean exit (no store/score/digest, no crash)")
    finally:
        run_mod.collect_all = original

    print("\nALL M8 CHECKS PASSED ✅")


if __name__ == "__main__":
    main()
