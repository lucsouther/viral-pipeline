# Roadmap (living)

Where the project has been and where it's going. For *how it works now* see
[`ARCHITECTURE.md`](./ARCHITECTURE.md); for the original spec see [`plan.md`](./plan.md).

---

## ✅ v1 — initial build (M1–M9) — COMPLETE

The pipeline was built and shipped milestone-by-milestone, each verified by an offline
check in `tests/` against captured real Apify fixtures:

| Milestone | Result |
|---|---|
| M1 Scaffold + config loader | `pipeline/config.py`, `config.yaml`, `requirements.txt` |
| M2 Collector + payload inspection | `pipeline/collector.py` (IG) — real shapes captured |
| M3 Normalize → unified schema | `pipeline/normalize.py` (IG) |
| M4 DB: model + upsert/dedup | `pipeline/db.py` |
| M5 Add TikTok + resilience | collector + normalizer (both platforms) |
| M6 Scoring | `pipeline/score.py` |
| M7 Digest (CSV/HTML) | `pipeline/digest.py` |
| M8 `run.py` orchestration | end-to-end |
| M9 GitHub Actions schedule | `.github/workflows/run.yml` (daily cron + secrets) |

Deployed to GitHub (`viral-pipeline` repo); the daily Action runs the pipeline in the cloud.

---

## ✅ Post-v1 — quality & relevance overhaul — COMPLETE (committed `307504b`)

Driven by real-world digest problems. All tested and pushed:

1. **Recency + metric redesign** — replaced lifetime `views_per_follower` with
   time-normalized `reach_rate`; added a hard **14-day recency gate** (on `posted_at`) and a
   **sleeper lane** for older standouts. Fixed "a 2022 post ranks #2 every run."
2. **Richer composite** — 6 signals computed; virality is a weighted average over the signals
   a post actually has.
3. **Quality floors** — **success floor** (engagement ≥ 50 OR views ≥ 1000) + **2-keyword-match
   relevance gate**; composite restructured to **`virality × relevance`** so relevance can no
   longer manufacture a score. Fixed "0-engagement bot post ranked #4" and
   "off-topic Lamborghini post tagged #startup."
4. **Per-platform split** — TikTok and Instagram each get their own CSV/HTML + **a separate
   Slack message** (top 5 most viral each, link unfurling disabled).
5. **Tighter targeting + cost** — more specific hashtags + TikTok `search_terms`;
   removed the *charged*, unreliable `oldestPostDateUnified` TikTok input.

---

## 🔴 Open blockers (resolve to get clean digests flowing)

- **Apify credits exhausted (~$0.27 left).** The TikTok actor can't launch, so live runs
  return 0 TikTok items. **Action: top up / upgrade at console.apify.com/billing, or wait for
  the monthly free-tier reset.** (Optionally reduce cost: lower `results_limit`, drop
  `search_terms`.)
- **Instagram digest is usually empty** — the IG scraper returns ultra-recent, low-engagement
  posts that the success floor (correctly) rejects. See backlog #1.
- **Local dev on iCloud** — keep the project off `~/Desktop` (iCloud) or local runs hang
  (Errno 60). Move to e.g. `~/dev/scraper` + recreate the venv.

---

## 🧭 Backlog / next session (prioritized)

1. **Fix Instagram quality (the big one).** The IG hashtag "Recent" feed is the root problem.
   Options, best first:
   - **Scrape curated `instagram.profiles`** (10–30 niche accounts) instead of/alongside
     hashtags — real engagement + Reel view counts.
   - **Minimum-age gate** (e.g. only posts ≥ 2 days old) so a post has had time to accumulate
     engagement before we judge it — helps both platforms.
   - **Scrape Reels** (`apify/instagram-reel-scraper`) for `videoPlayCount`.
2. **"Always post both" Slack option** — currently an empty platform's message is skipped.
   Add a config toggle to post a "no qualifying posts this run" message so you always get two.
3. **Cost controls** — a per-run Apify budget / `results_limit` tuning; surface estimated cost.
4. **Postgres persistence** (`DATABASE_URL`) — enables cross-run dedup + a "🆕 new since last
   digest" filter so the same trending post doesn't repeat day to day.
5. **Profile/Reels collection paths** generalized; possibly more platforms.

---

## ▶ Start here in a new session

1. Read [`ARCHITECTURE.md`](./ARCHITECTURE.md) for current behavior.
2. Confirm the project is **off iCloud** and the venv imports work
   (`.venv/bin/python tests/check_digest.py` should be instant + green).
3. Check Apify credit. With credit, `python run.py --limit 5` should post the Slack digests.
4. Pick up backlog **#1 (Instagram quality)** — that's the highest-impact next step.
