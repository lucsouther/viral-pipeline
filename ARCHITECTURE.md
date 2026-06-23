# Architecture (current state)

How the pipeline actually works **as built today** — the source of truth for behavior.
`plan.md` is the original spec (some of it has since evolved); this doc reflects reality.
For where we're going, see [`roadmap.md`](./roadmap.md).

## Data flow

```
Apify actors          collector        normalize        db (SQLite)        score             digest
(IG + TikTok)   ──▶   collect_all  ──▶ normalize()  ──▶ upsert_posts  ──▶  score_and_store ──▶ build_digest
                      (parallel,        (→ unified      (dedup on          (signals +          (per-platform:
                       resilient)        schema)         platform,post_id)  composite)          CSV/HTML + Slack)
```

`run.py` orchestrates the whole chain. GitHub Actions runs `run.py` on a daily cron.

## Modules (`pipeline/`)

| Module | Responsibility |
|---|---|
| `config.py` | `load_config()` merges `.env` secrets + `config.yaml` tunables into one `Config`; fails loudly if `APIFY_TOKEN` is missing. |
| `collector.py` | `collect_all([platforms])` runs each actor in parallel (one thread each) and **isolates failures** (one platform erroring → `[]`, the other continues). `build_instagram_input` / `build_tiktok_input` build actor inputs from config. Has an inspection CLI: `python -m pipeline.collector <platform> --limit N`. |
| `normalize.py` | `normalize(platform, item)` dispatch → `normalize_instagram` / `normalize_tiktok`, mapping each actor's real payload into the unified schema. Defensive `.get()` access; timestamps → tz-aware UTC; full original kept in `raw`. |
| `db.py` | SQLAlchemy `Post` model; `make_engine` (+ idempotent `_ensure_columns` migration); `upsert_posts` (dedup on `(platform, post_id)`); `write_scores`; query helpers `top_posts` / `sleeper_posts` (the digest's selection gates live here). |
| `score.py` | `score_rows` computes the virality signals + composite; `score_and_store` scores the whole table and writes back; `relevance()` keyword matcher. |
| `digest.py` | `build_digest` produces a **separate digest per platform** (CSV + HTML + one Slack message each). `slack_message`, `_display_row`, `_hook`, `_why`. |
| `run.py` (root) | Linear orchestration; injectable `cfg`/`engine`/`now` for tests; resilient + clean on empty collection. |

## Unified schema (`Post`)

`platform, post_id` (unique key) · `url, author_handle, author_followers, caption,
hashtags (JSON), sound_id, sound_name, duration_sec, posted_at, scraped_at, views, likes,
comments, shares, saves, raw (JSON)` · **score columns:** `views_per_follower, reach_rate,
velocity, engagement_rate, shareability, recency_weight, relevance, composite_score, scored_at`.

Datetimes stored naive-UTC (SQLite drops tzinfo); read paths re-attach UTC. Dedup upsert is
dialect-isolated so Postgres can drop in via `DATABASE_URL`.

## Scoring model — **SUCCESS × FIT**

The score answers "is this *actually viral* AND *clearly on-topic*?"

```
engagement   = likes + comments + shares + saves
days/hours   = since posted (hours floored at 1)

# 4 virality signals (batch-relative min-max normalized):
reach_rate          = (views / max(followers,1)) / max(days, 1)   # breakout speed
shareability        = (shares + saves) / views
engagement_velocity = engagement / hours
engagement_rate     = engagement / views

virality  = weighted AVERAGE over the signals a post actually HAS
            (weights: reach .35, shareability .30, eng_velocity .18, eng_rate .17)
composite = virality * relevance
```

Key properties:
- **Averaging over *present* signals** keeps platforms comparable: Instagram hashtag posts
  have no views/followers, so their virality rests on `engagement_velocity` alone instead of
  being diluted to ~0 by the missing signals.
- **`relevance` is a multiplier, not an additive term** → a post with no real performance
  scores ~0 no matter how many niche hashtags it has (kills hashtag-stuffed dead posts).
- **`reach_rate` is time-normalized** (replaces lifetime `views_per_follower`) so years-old
  mega-posts don't permanently win. `views_per_follower` is kept only for display + the
  sleeper lane.
- **`recency_weight`** is computed/stored/displayed but **not in the composite** — recency is
  enforced by the window gate + a `posted_at` tiebreaker instead.
- Normalization is **batch-relative**, so composite scores are NOT comparable across runs.

## Digest selection — the gates (in `db.top_posts`, per platform)

A post must clear ALL of these to appear in a platform's main digest:
1. `composite_score IS NOT NULL`
2. `platform == <this platform>` (the digest is split per platform)
3. **Recency gate:** `posted_at` within `window_days` (14)
4. **Fit gate:** `relevance ≥ max(min_relevance, min_keyword_matches / len(keywords))`
   → effectively **≥ 2 keyword matches** (drops single-incidental-hashtag posts)
5. **Success floor:** `engagement ≥ min_engagement (50)` **OR** `views ≥ min_views (1000)`
   (drops 0-engagement bot posts)
6. Order by `composite_score DESC, posted_at DESC`, limit `top_n`.

**Sleeper lane:** per platform, posts *older* than the window with exceptional lifetime
`views_per_follower ≥ sleeper_min_reach` (10), top `sleeper_count` (3) — so genuine evergreen
standouts aren't lost to the recency gate.

## Output

- **Per platform:** `out/digest_<platform>_<stamp>.csv` (full breakdown incl. engagement +
  every signal) and `.html` (hook-led table + sleeper section). `out/` is gitignored.
- **Slack:** one message per platform (`🎵 TikTok` / `📸 Instagram`), top `slack_top_n` (5)
  most viral, hook-led + engagement-forward, link unfurling disabled. An empty platform is
  **skipped** (no message) — see roadmap for the "always post both" option.

## Config knobs (`config.yaml`)

`niche_keywords` · per-platform `hashtags/profiles/search_terms/results_limit/days_back` ·
`scoring.weights` (4 virality signals) + `half_life_hours, min_relevance,
min_keyword_matches, min_engagement, min_views, normalization` · `digest.top_n,
slack_top_n, window_days, sleeper_count, sleeper_min_reach, output_dir`.

## Deployment

`.github/workflows/run.yml`: daily cron + manual `workflow_dispatch`; secrets `APIFY_TOKEN`
(+ optional `DATABASE_URL`, `SLACK_WEBHOOK_URL`); uploads `out/` as an artifact. **SQLite is
ephemeral per Action run** (fresh DB each time) — fine for a per-run digest; set
`DATABASE_URL` to Postgres for cross-run history/dedup.

## Known limitations (read before continuing)

1. **Instagram data quality.** `apify/instagram-scraper` hashtag mode returns the *Recent*
   feed (newest-first, no sort control) — ultra-fresh, low-engagement posts from random
   accounts, and **no views/followers**. So IG virality = engagement_velocity only, and most
   IG posts get filtered by the success floor → the IG digest is often empty. **Fix (deferred):
   scrape curated `profiles` + add a minimum-age gate + use Reels for view counts.**
2. **Apify credits.** Free tier is small; `clockworks/tiktok-scraper` costs more per run, and
   some date-filter inputs are *charged* features (we removed `oldestPostDateUnified` for this
   reason). A near-empty balance makes the TikTok run fail (caught → 0 items).
3. **Local dev on iCloud.** If the project lives on `~/Desktop` (iCloud-synced), the `.venv`
   gets cloud-evicted and Python imports **time out (Errno 60)**. Keep the project off iCloud
   (e.g. `~/dev/scraper`). GitHub Actions is unaffected.
4. **Cross-run novelty.** With ephemeral SQLite there's no memory, so a still-trending post can
   recur across daily digests. Strict "new since last run" needs Postgres + a `first_seen` flag.
