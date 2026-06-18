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
    select,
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

    # --- score columns, filled by M6 (nullable until then) ---
    views_per_follower: Mapped[float | None] = mapped_column(Float)
    velocity: Mapped[float | None] = mapped_column(Float)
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
_SCORE_FIELDS = ("views_per_follower", "velocity", "recency_weight", "relevance", "composite_score")


# --------------------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------------------

def make_engine(database_url: str | None = None, create: bool = True) -> Engine:
    """Create an engine (DATABASE_URL default from config) and ensure tables exist."""
    if database_url is None:
        database_url = load_config().database_url
    engine = create_engine(database_url)
    if create:
        Base.metadata.create_all(engine)
    return engine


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


def top_posts(
    engine: Engine,
    top_n: int = 20,
    days: int | None = None,
    min_relevance: float = 0.0,
) -> list[dict[str, Any]]:
    """Top N scored posts by composite_score desc, within `days`, relevance ≥ threshold."""
    stmt = select(Post).where(Post.composite_score.is_not(None))
    if min_relevance:
        stmt = stmt.where(Post.relevance >= min_relevance)
    if days is not None:
        cutoff = _to_naive_utc(datetime.now(timezone.utc) - timedelta(days=days))
        stmt = stmt.where(Post.scraped_at >= cutoff)
    stmt = stmt.order_by(Post.composite_score.desc()).limit(top_n)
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
