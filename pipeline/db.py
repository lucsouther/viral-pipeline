"""Storage layer (plan.md §5, §8).

SQLAlchemy model mirroring the unified schema, with upsert/dedup on the composite key
(platform, post_id) so re-runs UPDATE existing rows (refreshing metrics) rather than
inserting duplicates. Engine URL comes from config (DATABASE_URL), defaulting to a local
SQLite file. The dialect-specific upsert is isolated behind one function so a Postgres
backend swaps in with no caller changes.

Two distinct write paths, matching the pipeline milestones:
  - upsert_posts(): collection/normalization output — content + metrics + scraped_at.
    Deliberately does NOT touch score columns, so a re-scrape never clobbers scores.
  - write_scores(): scoring output (M6) — updates only the score columns by key.

Datetimes are stored as naive UTC (SQLite drops tzinfo); read paths re-attach UTC.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
    inspect,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from pipeline.config import load_config


class Base(DeclarativeBase):
    pass


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (UniqueConstraint("platform", "post_id", name="uq_platform_post_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # --- unified schema (plan.md §5) ---
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    post_id: Mapped[str] = mapped_column(String(128), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    author_handle: Mapped[str | None] = mapped_column(String(255))
    author_followers: Mapped[int | None] = mapped_column(Integer)
    caption: Mapped[str | None] = mapped_column(Text)
    hashtags: Mapped[list | None] = mapped_column(JSON)
    sound_id: Mapped[str | None] = mapped_column(String(128))
    sound_name: Mapped[str | None] = mapped_column(Text)
    duration_sec: Mapped[float | None] = mapped_column(Float)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    scraped_at: Mapped[datetime | None] = mapped_column(DateTime)
    views: Mapped[int | None] = mapped_column(Integer)
    likes: Mapped[int | None] = mapped_column(Integer)
    comments: Mapped[int | None] = mapped_column(Integer)
    shares: Mapped[int | None] = mapped_column(Integer)
    saves: Mapped[int | None] = mapped_column(Integer)
    raw: Mapped[dict | None] = mapped_column(JSON)

    # --- score columns, filled by the scorer (nullable until then) ---
    views_per_follower: Mapped[float | None] = mapped_column(Float)  # lifetime ratio (display/sleeper)
    reach_rate: Mapped[float | None] = mapped_column(Float)          # views/follower/day
    velocity: Mapped[float | None] = mapped_column(Float)            # engagement/hour
    engagement_rate: Mapped[float | None] = mapped_column(Float)     # engagement/views
    shareability: Mapped[float | None] = mapped_column(Float)        # (shares+saves)/views
    recency_weight: Mapped[float | None] = mapped_column(Float)
    relevance: Mapped[float | None] = mapped_column(Float)
    composite_score: Mapped[float | None] = mapped_column(Float)
    scored_at: Mapped[datetime | None] = mapped_column(DateTime)


# Content/metric fields written by upsert_posts (everything from §5; not the score cols).
_CONTENT_FIELDS: tuple[str, ...] = (
    "platform", "post_id", "url", "author_handle", "author_followers",
    "caption", "hashtags", "sound_id", "sound_name", "duration_sec",
    "posted_at", "scraped_at", "views", "likes", "comments", "shares", "saves", "raw",
)
_DATETIME_FIELDS = ("posted_at", "scraped_at", "scored_at")
_SCORE_FIELDS = (
    "views_per_follower", "reach_rate", "velocity", "engagement_rate",
    "shareability", "recency_weight", "relevance", "composite_score",
)
# Score columns added after v1 — back-filled onto an existing table by _ensure_columns().
_ADDED_SCORE_COLUMNS = ("reach_rate", "engagement_rate", "shareability")


# --------------------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------------------

def make_engine(database_url: str | None = None, create: bool = True) -> Engine:
    """Create an engine (DATABASE_URL default from config) and ensure tables/columns exist."""
    if database_url is None:
        database_url = load_config().database_url
    engine = create_engine(database_url)
    if create:
        Base.metadata.create_all(engine)
        _ensure_columns(engine)
    return engine


def _ensure_columns(engine: Engine) -> None:
    """Idempotent additive migration: ADD COLUMN for score columns introduced after v1.

    create_all() never ALTERs an existing table, so a pre-existing local viral.db would be
    missing the newer score columns. Cloud SQLite is recreated each run, so this is a no-op
    there. Only handles additive nullable FLOAT columns."""
    insp = inspect(engine)
    if "posts" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("posts")}
    missing = [c for c in _ADDED_SCORE_COLUMNS if c not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for col in missing:
            conn.execute(text(f"ALTER TABLE posts ADD COLUMN {col} FLOAT"))


# --------------------------------------------------------------------------------------
# Time helpers (store naive UTC; re-attach UTC on read)
# --------------------------------------------------------------------------------------

def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _as_aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _resolve_now(now: datetime | None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------------------
# Upsert / dedup
# --------------------------------------------------------------------------------------

def _content_values(row: dict[str, Any]) -> dict[str, Any]:
    v = {k: row.get(k) for k in _CONTENT_FIELDS}
    for k in _DATETIME_FIELDS:
        if k in v:
            v[k] = _to_naive_utc(v[k])
    return v


def upsert_posts(rows: Iterable[dict[str, Any]], engine: Engine) -> int:
    """Insert or update posts, deduping on (platform, post_id). Refreshes content/metrics
    and scraped_at on conflict; leaves score columns untouched. Returns rows processed."""
    values = [_content_values(r) for r in rows]
    if not values:
        return 0

    dialect = engine.dialect.name
    set_cols = [c for c in _CONTENT_FIELDS if c not in ("platform", "post_id")]

    with engine.begin() as conn:
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = sqlite_insert(Post.__table__)
            stmt = stmt.on_conflict_do_update(
                index_elements=["platform", "post_id"],
                set_={c: getattr(stmt.excluded, c) for c in set_cols},
            )
            conn.execute(stmt, values)
        elif dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(Post.__table__)
            stmt = stmt.on_conflict_do_update(
                index_elements=["platform", "post_id"],
                set_={c: getattr(stmt.excluded, c) for c in set_cols},
            )
            conn.execute(stmt, values)
        else:
            _portable_upsert(conn, values, set_cols)

    return len(values)


def _portable_upsert(conn, values: list[dict[str, Any]], set_cols: list[str]) -> None:
    """Dialect-agnostic fallback: try UPDATE, INSERT if no row matched."""
    table = Post.__table__
    for v in values:
        res = conn.execute(
            update(table)
            .where(table.c.platform == v["platform"], table.c.post_id == v["post_id"])
            .values(**{c: v[c] for c in set_cols})
        )
        if res.rowcount == 0:
            conn.execute(table.insert().values(**v))


# --------------------------------------------------------------------------------------
# Score writes (M6)
# --------------------------------------------------------------------------------------

def write_scores(scores: Iterable[dict[str, Any]], engine: Engine) -> int:
    """Update score columns for existing posts, keyed by (platform, post_id).

    Each score dict must contain platform, post_id, and any of the score fields. scored_at
    is stamped automatically. Returns the number of rows updated.
    """
    table = Post.__table__
    now = _to_naive_utc(datetime.now(timezone.utc))
    updated = 0
    with engine.begin() as conn:
        for s in scores:
            payload = {c: s[c] for c in _SCORE_FIELDS if c in s}
            payload["scored_at"] = now
            res = conn.execute(
                update(table)
                .where(table.c.platform == s["platform"], table.c.post_id == s["post_id"])
                .values(**payload)
            )
            updated += res.rowcount or 0
    return updated


# --------------------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------------------

def _post_to_dict(p: Post) -> dict[str, Any]:
    d = {c.name: getattr(p, c.name) for c in Post.__table__.columns}
    for k in _DATETIME_FIELDS:
        d[k] = _as_aware_utc(d.get(k))
    return d


def _engagement_expr():
    """SQL expression for total engagement = likes + comments + shares + saves (nulls→0)."""
    return (
        func.coalesce(Post.likes, 0)
        + func.coalesce(Post.comments, 0)
        + func.coalesce(Post.shares, 0)
        + func.coalesce(Post.saves, 0)
    )


def top_posts(
    engine: Engine,
    top_n: int = 20,
    posted_within_days: int | None = None,
    min_relevance: float = 0.0,
    min_engagement: int = 0,
    min_views: int = 0,
    platform: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Top N scored posts by composite_score desc (posted_at desc as tiebreaker), posted
    within `posted_within_days` (recency gate on posted_at), relevance ≥ threshold, and
    clearing the success floor: engagement ≥ min_engagement OR views ≥ min_views. Pass
    `platform` to restrict to one platform (for per-platform digests). `now` (default current
    UTC) anchors the window so callers/tests can pin the "as of" time."""
    stmt = select(Post).where(Post.composite_score.is_not(None))
    if platform:
        stmt = stmt.where(Post.platform == platform)
    if min_relevance:
        stmt = stmt.where(Post.relevance >= min_relevance)
    if posted_within_days is not None:
        cutoff = _to_naive_utc(_resolve_now(now) - timedelta(days=posted_within_days))
        stmt = stmt.where(Post.posted_at.is_not(None), Post.posted_at >= cutoff)
    if min_engagement or min_views:
        conds = []
        if min_engagement:
            conds.append(_engagement_expr() >= min_engagement)
        if min_views:
            conds.append(Post.views >= min_views)  # NULL views fail this in SQL (TikTok only)
        stmt = stmt.where(or_(*conds))
    stmt = stmt.order_by(Post.composite_score.desc(), Post.posted_at.desc()).limit(top_n)
    with Session(engine) as session:
        return [_post_to_dict(p) for p in session.execute(stmt).scalars().all()]


def sleeper_posts(
    engine: Engine,
    older_than_days: int,
    limit: int = 3,
    min_reach: float = 10.0,
    platform: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Older standouts: posts OLDER than the recency window with exceptional lifetime
    views_per_follower (≥ min_reach), ranked by that ratio. Surfaces evergreen outliers the
    main (recent-only) list gates out, so genuine standouts aren't missed. Pass `platform`
    to restrict to one platform."""
    cutoff = _to_naive_utc(_resolve_now(now) - timedelta(days=older_than_days))
    conds = [
        Post.posted_at.is_not(None),
        Post.posted_at < cutoff,
        Post.views_per_follower.is_not(None),
        Post.views_per_follower >= min_reach,
    ]
    if platform:
        conds.append(Post.platform == platform)
    stmt = select(Post).where(*conds).order_by(Post.views_per_follower.desc()).limit(limit)
    with Session(engine) as session:
        return [_post_to_dict(p) for p in session.execute(stmt).scalars().all()]


def all_posts(engine: Engine) -> list[dict[str, Any]]:
    """Every post as a plain dict (datetimes re-attached to UTC) — the scoring batch."""
    with Session(engine) as session:
        return [_post_to_dict(p) for p in session.execute(select(Post)).scalars().all()]


def count_posts(engine: Engine) -> int:
    with Session(engine) as session:
        return int(session.execute(select(func.count()).select_from(Post)).scalar_one())


def duplicate_keys(engine: Engine) -> list[tuple[str, str, int]]:
    """Return (platform, post_id, count) groups with count > 1 — should always be empty."""
    with Session(engine) as session:
        rows = session.execute(
            select(Post.platform, Post.post_id, func.count().label("n"))
            .group_by(Post.platform, Post.post_id)
            .having(func.count() > 1)
        ).all()
    return [(r.platform, r.post_id, r.n) for r in rows]
