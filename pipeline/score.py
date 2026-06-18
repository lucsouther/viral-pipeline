"""Scoring (plan.md §6): per-row virality signals + a batch-relative weighted composite.

The value of the pipeline lives here: surface genuine outliers (high views relative to
the account's reach, fast engagement) rather than raw view counts. Signals:

    views_per_follower = views / max(followers, 1)         # outlier signal
    hours_since_posted = (scraped_at - posted_at) hrs, ≥ 1
    velocity           = (likes + comments + saves) / hours
    recency_weight     = exp(-hours / half_life_hours)     # time decay, 0..1
    relevance          = matched niche keywords / total    # 0..1

    composite = w_vpf*norm(vpf) + w_vel*norm(velocity) + w_rec*recency + w_rel*relevance

`norm(...)` is min-max across the current batch (config: scoring.normalization, default
"minmax"; "zscore" also supported). Because it is batch-relative, composite scores are
NOT comparable across runs — only within one run's digest.

Null policy (explicit, per the spec's "handle missing gracefully"):
  - views or followers missing  -> views_per_follower = NaN -> contributes 0 to composite
    (and is stored as NULL). Instagram hashtag scrapes have no views/followers, so those
    posts score on velocity + recency + relevance only.
  - likes/comments/saves missing -> treated as 0 in velocity.
  - posted_at missing           -> hours unknown -> velocity NaN (->0), recency_weight 0.
  - min == max in a batch (incl. single-row) -> that signal normalizes to 0 (no div-by-0).
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

import pandas as pd

DEFAULT_WEIGHTS = {"vpf": 0.35, "velocity": 0.35, "recency": 0.15, "relevance": 0.15}

# Score fields written back to the DB (must match db._SCORE_FIELDS).
SCORE_FIELDS = ("views_per_follower", "velocity", "recency_weight", "relevance", "composite_score")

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
        saves = r.get("saves") or 0
        hours = _hours_since(r.get("posted_at"), r.get("scraped_at"), now)

        vpf = (views / max(followers, 1)) if (views is not None and followers is not None) else math.nan
        velocity = ((likes + comments + saves) / hours) if hours is not None else math.nan
        recency = math.exp(-hours / half_life) if hours is not None else 0.0

        recs.append({
            "platform": r["platform"],
            "post_id": r["post_id"],
            "views_per_follower": vpf,
            "velocity": velocity,
            "recency_weight": recency,
            "relevance": relevance(r.get("caption"), r.get("hashtags"), keywords),
        })

    df = pd.DataFrame(recs)
    n_vpf = _normalize(df["views_per_follower"], method)
    n_vel = _normalize(df["velocity"], method)
    df["composite_score"] = (
        weights["vpf"] * n_vpf
        + weights["velocity"] * n_vel
        + weights["recency"] * df["recency_weight"].astype(float)
        + weights["relevance"] * df["relevance"].astype(float)
    )

    out: list[dict[str, Any]] = []
    for rec, composite in zip(recs, df["composite_score"].tolist()):
        out.append({
            "platform": rec["platform"],
            "post_id": rec["post_id"],
            # store raw signal values (NaN -> None) for transparency in the digest
            "views_per_follower": _nan_to_none(rec["views_per_follower"]),
            "velocity": _nan_to_none(rec["velocity"]),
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
