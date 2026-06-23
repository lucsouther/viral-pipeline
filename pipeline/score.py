"""Scoring (plan.md §6): per-row virality signals + a batch-relative weighted composite.

The value of the pipeline lives here: surface genuine *recent breakouts* rather than raw
view counts or all-time fame. Six signals are computed per post; four are batch-normalized
to [0,1] and two (relevance, recency) are already in [0,1]; all are blended into one score.

    engagement         = likes + comments + shares + saves
    hours_since_posted = (scraped_at - posted_at) hrs, ≥ 1 ;  days = hours/24
    views_per_follower = views / max(followers, 1)              # lifetime ratio (display/sleeper)
    reach_rate         = views_per_follower / max(days, 1)      # breakout SPEED (time-normalized)
    shareability       = (shares + saves) / views              # spread signal
    engagement_velocity= engagement / hours                    # momentum right now
    engagement_rate    = engagement / views                    # stickiness
    recency_weight     = exp(-hours / half_life_hours)          # time decay, 0..1 (tiebreaker)
    relevance          = matched niche keywords / total         # 0..1

    virality  = weighted average of the normalized virality signals PRESENT for the post
                (reach_rate, shareability, engagement_velocity, engagement_rate)
    composite = virality * relevance        # SUCCESS × FIT

`norm(...)` is min-max across the current batch (config: scoring.normalization, default
"minmax"). Batch-relative, so composite scores are NOT comparable across runs.

Why this shape: SUCCESS (virality) is the foundation — a post with no real reach/engagement
scores ~0 no matter how on-topic, which kills hashtag-stuffed dead posts. FIT (relevance)
is a *multiplier*, not an additive term, so it modulates a genuinely successful post but can
never manufacture a score. Averaging only the signals PRESENT keeps platforms comparable:
Instagram hashtag posts (no views/followers) score on engagement_velocity alone rather than
being diluted to ~0 by missing signals. Recency is handled by the digest's window gate +
a posted_at tiebreaker, not by the score. `views_per_follower` is kept for display + the
sleeper lane only (lifetime ratio; not in the composite).

Null policy (explicit):
  - views or followers missing -> reach_rate / shareability / engagement_rate = NaN ->
    contribute 0 to composite (stored as NULL). Instagram hashtag scrapes have no
    views/followers, so those posts score on engagement_velocity + recency + relevance.
  - likes/comments/shares/saves missing -> treated as 0.
  - posted_at missing -> hours unknown -> time-based signals NaN (->0), recency 0.
  - min == max in a batch (incl. single-row) -> that signal normalizes to 0 (no div-by-0).
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

import pandas as pd

# Weights for the 4 virality signals (averaged over those present per post). relevance is a
# multiplier (not weighted here) and recency is a gate/tiebreaker, so neither appears below.
DEFAULT_WEIGHTS = {
    "reach": 0.35,                # reach_rate (breakout speed)
    "shareability": 0.30,         # (shares + saves) / views
    "engagement_velocity": 0.18,  # engagement / hour
    "engagement_rate": 0.17,      # engagement / views
}

# Score fields written back to the DB (must match db._SCORE_FIELDS).
SCORE_FIELDS = (
    "views_per_follower", "reach_rate", "velocity", "engagement_rate",
    "shareability", "recency_weight", "relevance", "composite_score",
)

_WORD_RE = re.compile(r"[a-z0-9]+")
# Split a hashtag like "SoftwareDevelopment" / "AIStartup" into ["software","development"] etc.
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------

def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hours_since(posted_at: datetime | None, scraped_at: datetime | None, now: datetime) -> float | None:
    if posted_at is None:
        return None
    end = _aware(scraped_at) or now
    delta_h = (end - _aware(posted_at)).total_seconds() / 3600.0
    return max(delta_h, 1.0)


def _terms(caption: str | None, hashtags: list[str] | None) -> set[str]:
    """Bag of lowercased terms from a post: caption words + hashtags (whole and split)."""
    terms: set[str] = set()
    for h in hashtags or []:
        h = str(h)
        terms.add(h.lower())
        for part in _CAMEL_RE.findall(h):
            terms.add(part.lower())
    for w in _WORD_RE.findall((caption or "").lower()):
        terms.add(w)
    return terms


def relevance(caption: str | None, hashtags: list[str] | None, keywords: list[str]) -> float:
    """Fraction of niche keywords matched in caption + hashtags (0..1).

    Single-word keywords match on exact terms (no substring, so "ai" won't match "email").
    Multi-word keywords match if all words appear, or the despaced form matches a hashtag.
    """
    kws = [k.lower().strip() for k in (keywords or []) if k and str(k).strip()]
    if not kws:
        return 0.0
    terms = _terms(caption, hashtags)
    matched = 0
    for kw in kws:
        words = kw.split()
        if len(words) == 1:
            if kw in terms:
                matched += 1
        elif all(w in terms for w in words) or kw.replace(" ", "") in terms:
            matched += 1
    return matched / len(kws)


def _normalize(series: pd.Series, method: str = "minmax") -> pd.Series:
    """Batch-relative normalization. NaN -> 0; degenerate (min==max / empty) -> all 0."""
    s = pd.to_numeric(series, errors="coerce").astype(float)
    valid = s.dropna()
    zeros = pd.Series(0.0, index=s.index)
    if valid.empty:
        return zeros
    if method == "zscore":
        std = valid.std(ddof=0)
        return zeros if std == 0 else ((s - valid.mean()) / std).fillna(0.0)
    lo, hi = valid.min(), valid.max()
    if hi == lo:
        return zeros
    return ((s - lo) / (hi - lo)).fillna(0.0)


def _nan_to_none(v: Any) -> float | None:
    return None if pd.isna(v) else float(v)


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------

def score_rows(
    rows: list[dict[str, Any]],
    scoring_cfg: dict[str, Any] | None = None,
    keywords: list[str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Compute signals + composite for a batch. Returns one score dict per row
    (platform, post_id + SCORE_FIELDS), ready for db.write_scores()."""
    if not rows:
        return []
    scoring_cfg = scoring_cfg or {}
    keywords = keywords or []
    now = _aware(now) or datetime.now(timezone.utc)

    weights = {**DEFAULT_WEIGHTS, **(scoring_cfg.get("weights") or {})}
    half_life = float(scoring_cfg.get("half_life_hours") or 48)
    method = str(scoring_cfg.get("normalization") or "minmax").lower()

    recs: list[dict[str, Any]] = []
    for r in rows:
        views, followers = r.get("views"), r.get("author_followers")
        likes = r.get("likes") or 0
        comments = r.get("comments") or 0
        shares = r.get("shares") or 0
        saves = r.get("saves") or 0
        engagement = likes + comments + shares + saves
        hours = _hours_since(r.get("posted_at"), r.get("scraped_at"), now)
        views_ok = views is not None and views > 0

        vpf = (views / max(followers, 1)) if (views is not None and followers is not None) else math.nan
        days = (hours / 24.0) if hours is not None else None
        reach_rate = (vpf / max(days, 1.0)) if (not math.isnan(vpf) and days is not None) else math.nan
        velocity = (engagement / hours) if hours is not None else math.nan
        engagement_rate = (engagement / views) if views_ok else math.nan
        shareability = ((shares + saves) / views) if views_ok else math.nan
        recency = math.exp(-hours / half_life) if hours is not None else 0.0

        recs.append({
            "platform": r["platform"],
            "post_id": r["post_id"],
            "views_per_follower": vpf,
            "reach_rate": reach_rate,
            "velocity": velocity,
            "engagement_rate": engagement_rate,
            "shareability": shareability,
            "recency_weight": recency,
            "relevance": relevance(r.get("caption"), r.get("hashtags"), keywords),
        })

    df = pd.DataFrame(recs)
    # Virality = weighted average over the signals PRESENT (non-NaN) for each post, so a
    # post is only judged on signals it actually has (IG hashtag posts have only velocity).
    norm = {
        "reach": _normalize(df["reach_rate"], method),
        "shareability": _normalize(df["shareability"], method),
        "engagement_velocity": _normalize(df["velocity"], method),
        "engagement_rate": _normalize(df["engagement_rate"], method),
    }
    raw = {
        "reach": df["reach_rate"],
        "shareability": df["shareability"],
        "engagement_velocity": df["velocity"],
        "engagement_rate": df["engagement_rate"],
    }
    num = pd.Series(0.0, index=df.index)
    den = pd.Series(0.0, index=df.index)
    for key, nseries in norm.items():
        present = raw[key].notna()
        w = float(weights.get(key, 0.0))
        num = num + (nseries * w).where(present, 0.0)
        den = den + pd.Series(w, index=df.index).where(present, 0.0)
    virality = (num / den).where(den > 0, 0.0)
    # SUCCESS × FIT: relevance multiplies (post must be both successful AND on-topic).
    df["composite_score"] = virality * df["relevance"].astype(float)

    out: list[dict[str, Any]] = []
    for rec, composite in zip(recs, df["composite_score"].tolist()):
        out.append({
            "platform": rec["platform"],
            "post_id": rec["post_id"],
            # store raw signal values (NaN -> None) for transparency in the digest
            "views_per_follower": _nan_to_none(rec["views_per_follower"]),
            "reach_rate": _nan_to_none(rec["reach_rate"]),
            "velocity": _nan_to_none(rec["velocity"]),
            "engagement_rate": _nan_to_none(rec["engagement_rate"]),
            "shareability": _nan_to_none(rec["shareability"]),
            "recency_weight": float(rec["recency_weight"]),
            "relevance": float(rec["relevance"]),
            "composite_score": float(composite),
        })
    return out


def score_and_store(engine, cfg, now: datetime | None = None) -> list[dict[str, Any]]:
    """Load the full table as the batch, score it, write scores back. Returns the scores."""
    from pipeline.db import all_posts, write_scores

    rows = all_posts(engine)
    scores = score_rows(rows, cfg.scoring, cfg.niche_keywords, now=now)
    write_scores(scores, engine)
    return scores
