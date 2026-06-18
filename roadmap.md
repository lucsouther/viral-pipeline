# Build Roadmap: Viral Content Discovery Pipeline

This roadmap is the **how/when** for the spec in [`plan.md`](./plan.md) (the **what**).
It refines the 9-milestone order in `plan.md` §13 into a dependency-aware sequence with
a clear critical path, cheap-validation gates, and explicit per-step acceptance criteria.
It references the spec rather than restating it.

## Decisions locked in

These shape every path and scope choice below:

- **Layout — flat in `scraper/`.** `run.py`, `pipeline/`, `config.yaml` live at the repo
  root. The `viral-pipeline/` nesting in `plan.md` §4 is dropped (the working dir is
  already named `scraper`).
- **Slack — deferred from v1.** The digest emits CSV + HTML only. The Slack push stays in
  the code, gated on `SLACK_WEBHOOK_URL`, so it's additive later. It is **not** a required
  CI secret.
- **DB persistence — SQLite for v1, Postgres-ready.** Default `sqlite:///viral.db`;
  `DATABASE_URL` stays swappable so external Postgres can replace it for cross-run
  baselines later.
- **Normalization — min-max** (bounded `[0,1]`, reads consistently next to
  `recency_weight`/`relevance`). Documented in `score.py` + README.
- **Python — target 3.13** (3.13.2 is installed; spec says 3.11+). Pin it so CI matches.

---

## Critical path (one line)

```
config loader → collector (1 platform, limit=2) → INSPECT REAL OUTPUT
  → normalize → db (upsert) → +TikTok → score → digest → run.py → Actions
```

The single schedule-determining task is **inspecting one real Apify dataset payload
(M2)**. Every downstream field mapping in `normalize`/`score`/`db` descends from that
observed output — **not** from the §5 schema, which is a hypothesis. Treat the inspection
as a hard gate: do not write `normalize.py` from the spec; write it from the captured
payload.

---

## Milestones

Each milestone is independently verifiable. The **Acceptance** criterion *is* the test —
all runtime checks run at `results_limit: 2` for negligible Apify credit cost.

### M0 — Resolve open inputs (no code)

- **Goal:** unblock the build; nothing to code, just gather inputs.
- **Prereqs / inputs still owed by you:**
  - A valid **`APIFY_TOKEN`** (free tier is enough for limit=2 dev runs).
  - Real **niche keywords** — needed by M6; placeholders are fine until then.
  - A **GitHub repo** — needed only by M9.
- **Acceptance:** a token that loads from a local `.env`.
- **Risk:** building M6 against placeholder keywords makes relevance meaningless — have
  real keywords ready by then.

### M1 — Scaffold + config loader

- **Goal:** a runnable skeleton where `config.yaml`, `.env`, and a loader work together;
  nothing scrapes yet.
- **Files:** `requirements.txt` · `.env.example` · `.gitignore` · `config.yaml` ·
  `pipeline/__init__.py` · `pipeline/config.py` · `README.md`
  - `requirements.txt` (pinned): `apify-client`, `pandas`, `pyyaml`, `python-dotenv`,
    `SQLAlchemy`, `requests`, `tenacity` (backoff), `jinja2` (HTML).
  - `.env.example`: documents `APIFY_TOKEN`, `DATABASE_URL`, `SLACK_WEBHOOK_URL` — no real
    values.
  - `.gitignore`: `.env`, `*.db`, `__pycache__/`, `.venv/`, `out/`.
  - `config.yaml`: §11 shape, placeholder keywords.
  - `pipeline/config.py` *(new, not in §4)*: `load_dotenv()` once, merge YAML + env behind
    one accessor, fail loudly if `APIFY_TOKEN` is missing.
- **Key notes:** pin versions; verify every dep has a 3.13 wheel (install must actually
  complete).
- **Acceptance:** fresh-venv `pip install -r requirements.txt` succeeds;
  `load_config()` returns the parsed config and reads the token; `python -c "import pipeline"`
  is clean.
- **Risk:** low — only watch for a dependency without a 3.13 wheel.

### M2 — Collector: ONE platform, tiny limit, **INSPECT** ⟵ hard gate

- **Goal:** trigger Instagram `apify/instagram-scraper`, poll to terminal status, fetch
  dataset items at `results_limit: 2`, print/return raw items. **The real deliverable is a
  captured sample of the actual payload shape.**
- **Files:** `pipeline/collector.py` (single-platform path for now).
- **Prereqs:** `APIFY_TOKEN` in `.env`; one real hashtag/profile in `config.yaml`; the
  actor's **input-schema** keys (read the actor's Apify docs — actor-specific, don't guess).
- **Key notes:**
  - Use `apify-client` `.call()` (synchronous start + poll + wait) for the first cut; it
    wraps the §7 async/poll loop. Defer explicit async start to M5.
  - Read items from the run's `defaultDatasetId`; paginate `limit`/`offset`.
  - Add 5xx/429 retry with exponential backoff + jitter (`tenacity` or a small wrapper).
  - **`results_limit: 2`** — the canonical cheap-validation run.
- **Acceptance:** one-off invocation returns `SUCCEEDED` + 1–2 raw dicts; **manually record
  the real field names** (is views `playCount` / `videoPlayCount` / null? is
  `ownerUsername` present? where do hashtags live?). These notes are the input to M3.
- **Risks (highest in the project):**
  - Actor field names/nesting vary by actor version — §5 is a hypothesis.
  - `views`/`playCount` can be null for some post types — the scorer divides by it.
  - A wrong **input** key yields an empty-but-not-errored dataset that looks like "no
    results."

### M3 — Normalize: Instagram → unified schema

- **Goal:** `normalize_instagram(raw) -> dict` mapping the real payload into the §5 schema
  with graceful null handling.
- **Files:** `pipeline/normalize.py`.
- **Prereqs:** **M2's captured payload** (hard dependency).
- **Key notes:** map against observed fields; safe nested `.get()` access (missing →
  `None`, never `KeyError`); parse hashtags → `list[str]`; parse all timestamps to
  **tz-aware UTC**; `scraped_at = now(UTC)`; always keep the full original in `raw`;
  in-flight representation is a plain `dict` keyed by §5 fields (feeds db + pandas cleanly).
- **Acceptance:** M2 items map with **every §5 key present** (value or `None`),
  `platform == "instagram"`, `posted_at`/`scraped_at` tz-aware UTC, `hashtags` a list,
  `raw` round-trips; no crash on an item with a deliberately missing `views`.
- **Risk:** caption/hashtag location varies; some items have no caption; timestamp formats
  differ (parse explicitly, don't assume epoch vs ISO).

### M4 — DB: model + upsert/dedup (before scoring)

- **Goal:** persist normalized rows to SQLite with upsert on `(platform, post_id)` so
  re-runs UPDATE rather than duplicate; provide the top-N query helper.
- **Files:** `pipeline/db.py`.
- **Prereqs:** M3 output (normalized dicts).
- **Key notes:**
  - Model mirrors §5; engine from `DATABASE_URL`, default `sqlite:///viral.db`.
  - **Unique `(platform, post_id)`**; upsert via `sqlite_insert(...).on_conflict_do_update`,
    **isolated behind one function** so a Postgres `on_conflict` branch drops in later
    (keeps the §3 swap-to-Postgres claim honest).
  - Store `raw` as JSON text; score columns (`composite_score` + sub-signals) nullable now —
    M6 fills them.
  - Query helper: "top N by score desc, last X days, relevance ≥ threshold."
- **Acceptance:** run normalize→db **twice** on the same 2 items → still **2 rows** with
  refreshed `scraped_at` (proves UPDATE, not INSERT);
  `SELECT platform, post_id, count(*) ... GROUP BY 1,2` → all counts = 1; confirm UTC
  survives the round-trip (SQLite stores naive strings).
- **Risk:** SQLite JSON + tz-aware datetimes have quirks; on-conflict syntax is
  dialect-specific — the isolation matters for Postgres portability.

### M5 — Add TikTok to collector + normalizer

- **Goal:** both platforms produce the same unified rows into the same table.
- **Files:** modify `collector.py` + `normalize.py`.
- **Prereqs:** **inspect TikTok at limit=2 first** — `clockworks/tiktok-scraper` output
  differs substantially from IG (nested `authorMeta`, `musicMeta`).
- **Key notes:**
  - This is where the §7 **async-start + poll-both-in-parallel** pattern earns its place
    (start IG + TikTok, then poll both).
  - `normalize_tiktok` maps `authorMeta.name`, `playCount`, sound/music fields per the
    **real** payload. A `normalize(platform, item)` dispatch keeps `run.py` clean.
  - **Resilience becomes load-bearing (§7):** if one platform's run FAILS, log and continue
    with the other — one bad run must not abort the job.
- **Acceptance:** a both-platform run at limit=2 writes ~4 rows spanning both `platform`
  values, all §5 fields populated or null; deliberately break one platform's input (bad
  hashtag) → the other still completes and persists.
- **Risk:** TikTok fields are more deeply nested and version-sensitive; music metadata
  presence is inconsistent; parallel polling adds concurrency edge cases (one terminal, one
  still running).

### M6 — Score: signals + composite

- **Goal:** compute §6 signals + a weighted composite per row (batch-relative), write scores
  back; outliers rank above big-account posts.
- **Files:** `pipeline/score.py` (pandas: load batch → signals → normalize → composite →
  write back via `db.py`).
- **Prereqs:** rows in DB (M4/M5) + **real niche keywords** in `config.yaml`.
- **Key notes:**
  - Formulas per §6: `views_per_follower = views / max(followers, 1)`; `hours_since_posted`
    floored at 1; `velocity = (likes + comments + (saves or 0)) / hours`;
    `recency_weight = exp(-hours / half_life_hours)`;
    `relevance = matched_keywords / total_keywords` over caption+hashtags (case-folded,
    punctuation-handled) ∈ `[0,1]`.
  - `normalized(...)` = **min-max**, batch-relative — documented in code + README. (Scores
    aren't comparable across runs since they depend on batch peers — acceptable for a
    per-run digest; note it.)
  - **Null policy is critical:** decide explicitly for null `views`/`followers` (exclude
    from vpf / treat as 0 / impute) — a null→0 in a min-max denominator distorts the batch.
  - Filter/flag rows with `relevance < min_relevance` (config threshold).
  - Guard the degenerate single-row batch (`min == max` → ÷0 in min-max).
- **Acceptance:** seed a batch with one obvious outlier (low followers, high views) and one
  big-account post (high followers, high views, lower ratio) → the outlier's
  `composite_score` ranks higher; relevance=0 rows are excludable; no crash on null views.
- **Risk:** batch-relative scores aren't cross-run comparable; keyword matching needs
  case-folding or relevance silently reads near-zero.

### M7 — Digest: CSV + HTML (Slack deferred/gated)

- **Goal:** a ranked CSV + readable HTML table from the top-N query.
- **Files:** `pipeline/digest.py`.
- **Prereqs:** scored rows (M6); `digest.top_n` in config.
- **Key notes:**
  - Pull via the M4 top-N helper (don't re-query ad hoc).
  - HTML columns per §10: handle, platform, score, views/follower, velocity, link, caption
    snippet, sound — via Jinja2; **escape** captions (emoji/HTML) to avoid broken markup.
  - Write outputs to gitignored `out/`.
  - **Slack push present but gated on `SLACK_WEBHOOK_URL` — absent webhook = write files
    only, no error** (per the deferral decision). Keep the path so it's additive later.
- **Acceptance:** HTML ranking matches DB order and links resolve; CSV opens in a
  spreadsheet; with no `SLACK_WEBHOOK_URL`, it writes files silently.
- **Risk:** caption snippets contain HTML/emoji — escape them; Slack payload limits if
  `top_n` is large (only relevant once Slack is enabled).

### M8 — `run.py`: orchestrate the chain

- **Goal:** one command runs collect → normalize → score → store → digest end-to-end across
  both platforms.
- **Files:** `run.py`.
- **Prereqs:** M2–M7 individually green.
- **Key notes:** linear orchestration — load config → collect both (resilient) → normalize
  all → upsert → score batch → write scores → digest. An empty collection exits cleanly (a
  valid state, not a crash). Basic logging (start/end, per-platform counts, rows written,
  top score) so the Actions log is readable.
- **Acceptance:** `python run.py` at limit=2 completes end-to-end, prints a summary, and
  produces a non-empty digest reflecting the DB; run it **twice** → row count stays stable
  (dedup holds through the full pipeline).
- **Risk:** ordering bugs surface here (scoring before all rows inserted; digesting before
  scores written) — verify the sequence, not just the parts.

### M9 — GitHub Actions: schedule + secrets

- **Goal:** a scheduled workflow runs `run.py` on cron with secrets injected.
- **Files:** `.github/workflows/run.yml`.
- **Prereqs:** a GitHub repo; `APIFY_TOKEN` (+ optional `DATABASE_URL`) as repo secrets.
- **Key notes:**
  - Workflow: checkout → `setup-python` 3.13 → install → `python run.py` on
    `schedule: cron`.
  - **SQLite on Actions is ephemeral per run** — v1 accepts a per-run DB (no cross-run
    baseline/dedup). Swapping `DATABASE_URL` to Postgres/Supabase later restores cross-run
    dedup + historical baselines; that's the upgrade path, not a v1 requirement.
  - Do a manual `workflow_dispatch` at limit=2 **before** trusting the cron.
- **Acceptance:** manual trigger → green run, secrets resolved (no token in logs), digest
  artifact produced.
- **Risks:** ephemeral SQLite silently resets dedup/baselines each run until Postgres is
  wired; cron is UTC; never echo secrets.

---

## Dependency graph

```
M0 (inputs) ──> M1 (scaffold + config)
                     │
                     v
               M2 (collector IG, limit=2, INSPECT) ──> [HARD GATE: real payload captured]
                     │
                     v
               M3 (normalize IG) ──> M4 (db upsert/dedup)
                                          │
                                          v
                                    M5 (+ TikTok: collector + normalize)
                                          │
                                          v
                                    M6 (score)  ← needs real niche keywords
                                          │
                                          v
                                    M7 (digest CSV/HTML; Slack gated)
                                          │
                                          v
                                    M8 (run.py end-to-end)
                                          │
                                          v
                                    M9 (Actions; SQLite-ephemeral, Postgres-upgrade path)
```

**Cheap-validation gates (run at `results_limit: 2`):** M2 (first real call + payload
inspection), M5 (second-platform inspection + one-platform-fails resilience), M8 (full-chain
dry run), M9 (manual `workflow_dispatch` before cron). These four de-risk the most for
negligible Apify credits.

**Single biggest risk:** every field mapping in `normalize`/`score`/`db` descends from
M2/M5's **observed** actor output. Do not write `normalize.py` from the §5 spec — write it
from the captured payload.

---

## Spec → milestone coverage

| `plan.md` section | Milestone |
|---|---|
| §5 unified schema | M3 (defined), M4 (persisted) |
| §6 scoring | M6 |
| §7 collector | M2 (IG), M5 (TikTok + resilience) |
| §8 storage / upsert | M4 |
| §9 scheduling | M9 |
| §10 digest | M7 |
| §11 config | M1 |
| §12 env vars | M1 (`.env.example`), M9 (secrets) |

---

## Inputs still owed before building

1. A valid **`APIFY_TOKEN`** (before M2).
2. Real **niche keywords** (before M6).
3. A **GitHub repo** (before M9).
