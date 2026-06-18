# Viral Content Discovery Pipeline

A scheduled Python pipeline that collects short-form video content (Instagram Reels +
TikTok) via [Apify](https://apify.com), normalizes it into one schema, scores each item
for **virality within a niche** (surfacing genuine outliers relative to a baseline, not
just high raw view counts), stores results, and produces a ranked digest.

- **Spec:** [`plan.md`](./plan.md) — the *what*.
- **Build order:** [`roadmap.md`](./roadmap.md) — the *how/when*. Currently at milestone
  **M1 (scaffold + config loader)**.

## Setup

```bash
# 1. Create and activate a virtual environment (Python 3.13)
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure secrets
cp .env.example .env
#    then edit .env and set APIFY_TOKEN (required)

# 4. Edit config.yaml — set your niche_keywords and the hashtags/profiles to scrape.
```

## Configuration

- **`.env`** holds secrets (never committed): `APIFY_TOKEN` (required), `DATABASE_URL`
  and `SLACK_WEBHOOK_URL` (optional).
- **`config.yaml`** holds tunables (version-controlled): niche keywords, per-platform
  scrape inputs, scoring weights/thresholds, digest size.

Configuration is loaded and validated by `pipeline/config.py`:

```python
from pipeline import load_config
cfg = load_config()           # raises ConfigError if APIFY_TOKEN is missing
print(cfg.niche_keywords, cfg.database_url)
```

## Running

```bash
python run.py                 # all platforms, using config.yaml limits
python run.py --limit 2       # cheap dev run (2 results per platform)
python run.py --platforms tiktok
```

The run does: collect (both platforms, resilient) → normalize → upsert/dedup → score →
write CSV + HTML digests into `out/` (gitignored). Set `SLACK_WEBHOOK_URL` to also push the
top picks to Slack. Keep `results_limit: 2` while iterating.

### Verification

Each milestone has an offline check that runs against captured real fixtures:

```bash
python tests/check_normalize.py   # M3/M5 schema mapping
python tests/check_db.py          # M4 upsert/dedup + UTC round-trip
python tests/check_m5.py          # M5 cross-platform + failure isolation
python tests/check_score.py       # M6 outlier ranking + null handling
python tests/check_digest.py      # M7 CSV/HTML + Slack gating
python tests/check_run.py         # M8 full chain + dedup-on-rerun
```

## Status

| Milestone | What | State |
|---|---|---|
| M1 | Scaffold + config loader | ✅ done |
| M2 | Collector (Instagram), inspect payload | ✅ done (8 items captured) |
| M3 | Normalize Instagram → schema | ✅ done (`tests/check_normalize.py`) |
| M4 | DB: model + upsert/dedup | ✅ done (`tests/check_db.py`) |
| M5 | Add TikTok | ✅ done (`tests/check_m5.py`) |
| M6 | Scoring | ✅ done (`tests/check_score.py`) — set real niche keywords for live runs |
| M7 | Digest (CSV/HTML) | ✅ done (`tests/check_digest.py`) |
| M8 | `run.py` orchestration | ✅ done (`tests/check_run.py` + live `--limit 2` run) |
| M9 | GitHub Actions schedule | ✅ workflow written (`.github/workflows/run.yml`) — **needs a GitHub repo + `APIFY_TOKEN` secret to activate** |

## Notes

- Public content only; informs original content, not verbatim copying. See `plan.md` §15.
- v1 uses local SQLite (`viral.db`). Swap `DATABASE_URL` to Postgres for cross-run
  baselines/dedup under scheduling (`plan.md` §9).
