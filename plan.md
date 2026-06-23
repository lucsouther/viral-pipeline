# Project Plan: Viral Content Discovery Pipeline

## 1. Goal

Build a scheduled Python pipeline that collects short-form video content from
Instagram Reels and TikTok via the Apify platform, normalizes it into a single
schema, scores each item for "virality within our niche," stores results, and
produces a ranked digest of content worth studying or adapting.

The value of this project is **not** the collection (that is bought from Apify);
it is the **scoring layer** that surfaces genuine outliers relative to a baseline,
rather than just high raw view counts.

**Use case:** content/trend research. We surface viral *formats, hooks, sounds, and
trends* to inform original content — not to clone anyone's specific creative work.

## 2. Architecture / Data Flow

```
Apify actors  →  collector  →  normalizer  →  scorer  →  database  →  digest
(IG + TikTok)                                              ↑
                                                  dedup on (platform, post_id)
```

A single entrypoint (`run.py`) executes the chain end to end. A scheduler
(GitHub Actions, see §9) invokes `run.py` on a cadence.

## 3. Tech Stack

- **Language:** Python 3.11+
- **Collection:** `apify-client` (official library)
- **Storage:** SQLite via SQLAlchemy (v1 default; structured so a Postgres/Supabase
  connection string can replace it with no logic changes)
- **Scoring math:** `pandas`
- **Config:** `pyyaml`
- **Secrets:** `python-dotenv`
- **Notifications (optional):** `requests` (Slack incoming webhook)

Keep dependencies lean. Pin versions in `requirements.txt`.

## 4. Project Structure

```
viral-pipeline/
├── run.py                 # entrypoint: orchestrates the full pipeline
├── pipeline/
│   ├── __init__.py
│   ├── collector.py       # triggers Apify runs, polls, fetches dataset items
│   ├── normalize.py       # maps IG + TikTok shapes -> unified schema
│   ├── score.py           # computes virality signals + composite score
│   ├── db.py              # SQLAlchemy models, upsert/dedup, queries
│   └── digest.py          # builds ranked CSV/HTML + optional Slack push
├── config.yaml            # seeds, weights, thresholds (user-edited)
├── requirements.txt
├── .env.example           # documents required env vars (no real values)
├── .gitignore             # MUST ignore .env and *.db
└── README.md              # how to run locally
```

## 5. Unified Data Schema

The two platforms return different field shapes (e.g. Instagram uses
`ownerUsername`, TikTok uses `authorMeta.name`). `normalize.py` maps both into:

| field             | type      | notes                                        |
|-------------------|-----------|----------------------------------------------|
| platform          | str       | "instagram" | "tiktok"                       |
| post_id           | str       | platform's native id; part of dedup key      |
| url               | str       | canonical post URL                           |
| author_handle     | str       |                                              |
| author_followers  | int       | may be null if not returned                  |
| caption           | str       |                                              |
| hashtags          | list[str] | parsed from caption/metadata                 |
| sound_id          | str       | music/sound identifier if present            |
| sound_name        | str       |                                              |
| duration_sec      | float     | nullable                                     |
| posted_at         | datetime  | UTC                                          |
| scraped_at        | datetime  | UTC, set at ingest                           |
| views             | int       | IG play count / TikTok playCount; nullable   |
| likes             | int       |                                              |
| comments          | int       |                                              |
| shares            | int       | nullable                                     |
| saves             | int       | nullable                                     |
| raw               | JSON      | full original actor object, kept for later   |

**Rules:**
- Always preserve the original object in `raw` — fields we don't map today we may
  want next quarter.
- Handle missing fields gracefully; do not crash on a null. Field names/nesting
  vary by actor version, so read the actor's actual output rather than assuming.
- All timestamps stored as UTC.

## 6. Scoring Logic (`score.py`)

Compute these per row, then a weighted composite. Weights and thresholds come from
`config.yaml` so they can be tuned without code changes.

```
views_per_follower = views / max(author_followers, 1)
hours_since_posted = (scraped_at - posted_at) in hours, floored at 1
velocity           = (likes + comments + (saves or 0)) / hours_since_posted
recency_weight     = exp(-hours_since_posted / half_life_hours)   # time decay
relevance          = fraction of niche keywords matched in caption+hashtags (0..1)

composite_score = (
      w_vpf      * normalized(views_per_follower)
    + w_velocity * normalized(velocity)
    + w_recency  * recency_weight
    + w_relevance* relevance
)
```

- `normalized(...)` = min-max or z-score across the current batch (document choice).
- A row with `relevance == 0` should be filterable/excluded via a config threshold.
- Rationale: a 200k-view reel from a 10k-follower account is a real outlier; a
  2M-view post from a 5M account is not. `views_per_follower` + `velocity` capture
  that; raw views alone do not.

## 7. Collector Behavior (`collector.py`)

- Use `apify-client`. Auth via `APIFY_TOKEN` from environment (never hardcoded).
- Actor IDs (v1):
  - Instagram: `apify/instagram-scraper`
  - TikTok: `clockworks/tiktok-scraper`
- Drive actor **input** from `config.yaml` (hashtags, handles, search terms, result
  limits, date window). Do **not** rely on pre-saved console tasks — keep inputs in
  version control for reproducibility.
- Run pattern (per platform, run the two in parallel where practical):
  1. Start the run async (receive `runId` immediately).
  2. Poll `GET /v2/actor-runs/{runId}` until status is terminal
     (`SUCCEEDED`, `FAILED`, `ABORTED`, `TIMED-OUT`). The client wraps this.
  3. On success, read items from the run's `defaultDatasetId`, paginating with
     `limit`/`offset`.
- Resilience: retry 5xx/429 with exponential backoff + jitter; if one platform
  fails, log it and continue with the other (one bad run must not kill the job).
- Start every run with small result limits during development; scale once the
  schema mapping is confirmed.

## 8. Storage Behavior (`db.py`)

- SQLAlchemy model mirrors §5. Engine URL from `DATABASE_URL` env var, defaulting
  to a local `sqlite:///viral.db`.
- **Upsert / dedup on the composite key `(platform, post_id)`** — re-runs UPDATE the
  existing row (refreshing metrics + score) rather than inserting duplicates.
- Store `raw` as JSON text.
- Provide query helpers: "top N by composite_score in the last X days, relevance
  above threshold."

## 9. Scheduling (§ default: GitHub Actions)

- A scheduled workflow (`.github/workflows/run.yml`) runs `run.py` on a cron
  (e.g. daily). No server to maintain.
- `APIFY_TOKEN` (and optional `SLACK_WEBHOOK_URL`, `DATABASE_URL`) supplied as
  GitHub Actions repository secrets.
- Note: SQLite on Actions is ephemeral per run. For persistence across scheduled
  runs, either (a) commit the DB back to the repo as an artifact, or (b) use an
  external Postgres/Supabase via `DATABASE_URL`. Implement (b) when persistence
  matters; (a) or local cron is fine for early iteration.

## 10. Digest (`digest.py`)

- Pull top-N rows via the db query helper.
- Output a CSV and a readable HTML table (handle, platform, score, views/follower,
  velocity, link, caption snippet, sound).
- If `SLACK_WEBHOOK_URL` is set, POST the top picks to Slack. Otherwise just write
  the files.

## 11. Config (`config.yaml`) — shape

```yaml
niche_keywords: [keyword1, keyword2, ...]   # drive relevance scoring
instagram:
  hashtags: [...]
  profiles: [...]
  results_limit: 50
  days_back: 7
tiktok:
  hashtags: [...]
  profiles: [...]
  search_terms: [...]
  results_limit: 50
  days_back: 7
scoring:
  weights: { vpf: 0.35, velocity: 0.35, recency: 0.15, relevance: 0.15 }
  half_life_hours: 48
  min_relevance: 0.1
digest:
  top_n: 20
```

## 12. Environment Variables

| var               | required | purpose                                  |
|-------------------|----------|------------------------------------------|
| APIFY_TOKEN       | yes      | authenticate to Apify API                |
| DATABASE_URL      | no       | external DB; defaults to local SQLite    |
| SLACK_WEBHOOK_URL | no       | enable Slack digest                      |

Document these in `.env.example`. **Never commit real secrets;** `.gitignore` must
exclude `.env` and `*.db`.

## 13. Build Order (suggested milestones)

1. Scaffold project, `requirements.txt`, `.env.example`, `.gitignore`, config loader.
2. `collector.py` against ONE platform with a tiny result limit; confirm raw output.
3. `normalize.py` for that platform; verify the unified schema is populated.
4. `db.py` with upsert/dedup; confirm re-runs don't duplicate.
5. Add the second platform to collector + normalizer.
6. `score.py`; sanity-check that obvious outliers rank above big-account posts.
7. `digest.py` (CSV/HTML first, Slack last).
8. `run.py` wiring the full chain.
9. GitHub Actions workflow + secrets; do a scheduled dry run.

## 14. Out of Scope (v1)

- Downloading/storing the actual video files.
- Any logged-in or private-data scraping (public content only).
- A web UI/dashboard (CSV/HTML/Slack is sufficient for v1).
- Cross-account identity resolution beyond `(platform, post_id)` dedup.

## 15. Compliance Notes (keep in mind, not code)

- Collect **public** content only; stay on Apify's managed/public endpoints.
- Do not store or resell personal data in ways that violate privacy law (GDPR/CCPA).
- Scraping public data is broadly defensible but violates the platforms' ToS;
  this tool is for internal trend research, and output informs original content
  rather than verbatim copying of any specific creator's work.

## 16. Implementation status & deviations from this spec (current)

This document is the **original spec**. The pipeline has since been built (M1–M9) and
materially evolved. For *how it works today* the source of truth is
[`ARCHITECTURE.md`](./ARCHITECTURE.md); for what's done/next see [`roadmap.md`](./roadmap.md).
Key deviations from the sections above:

- **§6 Scoring — replaced.** No longer an additive weighted sum led by lifetime
  `views_per_follower`. Now: a **success × fit** model — `composite = virality × relevance`,
  where `virality` is the weighted average (over the signals a post actually has) of
  time-normalized **`reach_rate`**, **`shareability`**, **`engagement_velocity`**, and
  **`engagement_rate`**. `relevance` is a *multiplier* (can't manufacture a score for a dead
  post); recency is a hard window gate + `posted_at` tiebreaker, not a weight.
- **§10 Digest — split per platform.** Separate TikTok and Instagram digests (CSV + HTML +
  **two separate Slack messages**, top 5 most viral each, hook-led, unfurl disabled). Added a
  **success floor** (engagement ≥ 50 OR views ≥ 1000) and a **≥2-keyword-match relevance gate**
  to drop bot/off-topic posts, plus a **sleeper lane** for older standouts.
- **§9 Recency — added.** A 14-day `posted_at` gate (the spec's `days_back` is now used).
- **§11 Config — extended** with `scoring.{min_keyword_matches, min_engagement, min_views}`,
  `tiktok.search_terms`, and `digest.{window_days, slack_top_n, sleeper_*}`.
- **§7 Collector** — added best-effort date filters; **removed** the *charged* TikTok
  `oldestPostDateUnified` (recency is guaranteed by the post-collection gate instead).

**Known issues / deferred (see roadmap):** Instagram hashtag data is low-quality
(ultra-recent, low-engagement, no view counts) — fix via curated profiles + a minimum-age
gate + Reels. Apify free credit is the current run blocker. Keep the project off iCloud-synced
folders for local dev.
