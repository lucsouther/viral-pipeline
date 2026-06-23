# Viral Content Discovery Pipeline

A scheduled Python pipeline that collects short-form video content (Instagram Reels +
TikTok) via [Apify](https://apify.com), normalizes it into one schema, scores each item
for **virality within a niche** (surfacing genuine outliers relative to a baseline, not
just high raw view counts), stores results, and produces a ranked digest.

- **Architecture (how it works now):** [`ARCHITECTURE.md`](./ARCHITECTURE.md) — start here.
- **Spec (original):** [`plan.md`](./plan.md) · **Roadmap (done + next):** [`roadmap.md`](./roadmap.md).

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
write a **separate digest per platform** (`out/digest_<platform>_<stamp>.csv` + `.html`,
gitignored). If `SLACK_WEBHOOK_URL` is set, it posts **two Slack messages** — TikTok and
Instagram — each the top 5 most viral. Keep `results_limit` small while iterating.

> ⚠️ **Local dev:** keep this project **off iCloud-synced folders** (e.g. `~/Desktop`). iCloud
> evicts the `.venv` and Python imports time out (Errno 60). Use e.g. `~/dev/scraper`.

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

**v1 (M1–M9) complete and deployed**, plus a post-v1 quality/recency overhaul + per-platform
split (committed + pushed). Full detail in [`roadmap.md`](./roadmap.md).

**Current blockers / next up:**
- 🔴 **Apify credit exhausted** (~$0.27) — TikTok actor can't launch; top up or wait for the
  monthly reset.
- 📸 **Instagram digest is usually empty** — the IG hashtag scraper returns ultra-recent,
  low-engagement posts the success floor rejects. Highest-impact next task: scrape curated
  profiles + add a minimum-age gate (see roadmap backlog #1).
- 🧹 Move the project **off iCloud** for sane local dev.

## Notes

- Public content only; informs original content, not verbatim copying. See `plan.md` §15.
- Scheduled runs use ephemeral SQLite (fresh DB each Action run). Swap `DATABASE_URL` to
  Postgres for cross-run dedup/baselines and "new since last digest" filtering.
