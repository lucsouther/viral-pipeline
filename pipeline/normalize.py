"""Normalize raw Apify items into the unified schema (plan.md §5).

Written against the REAL payloads captured at the M2 gate, not the spec's guesses. Every
mapper is defensive: a missing or oddly-shaped field yields None, never a KeyError. The
full original object is always preserved under `raw` so fields we don't map today remain
available later.

Observed Instagram reality (apify/instagram-scraper, hashtag scrape):
  - id, url, ownerUsername, caption, likesCount, commentsCount present on every item.
  - hashtags is already a parsed list.
  - timestamp is ISO-8601 UTC (e.g. "2026-06-16T18:28:32.000Z").
  - views/videoDuration only appear on VIDEO posts; absent (None) on Image/Sidecar.
  - follower count is NOT returned by hashtag scrapes -> author_followers is None.
  - shares/saves are not exposed by Instagram at all -> always None.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable

# Unified schema fields, in plan.md §5 order. Every normalized row has exactly these keys.
SCHEMA_FIELDS: tuple[str, ...] = (
    "platform", "post_id", "url", "author_handle", "author_followers",
    "caption", "hashtags", "sound_id", "sound_name", "duration_sec",
    "posted_at", "scraped_at", "views", "likes", "comments", "shares", "saves", "raw",
)

_HASHTAG_RE = re.compile(r"#(\w+)")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _first(d: dict[str, Any], *keys: str) -> Any:
    """Return the first non-None value among the given keys."""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def _to_int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _to_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _parse_dt(v: Any) -> datetime | None:
    """Parse a timestamp into tz-aware UTC. Accepts ISO-8601 (incl. trailing 'Z'),
    epoch seconds, or an existing datetime. Returns None on anything unparseable."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc) if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, tz=timezone.utc)
    s = str(v).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hashtags_from_caption(caption: Any) -> list[str]:
    if not caption:
        return []
    return _HASHTAG_RE.findall(str(caption))


# --------------------------------------------------------------------------------------
# Instagram
# --------------------------------------------------------------------------------------

def _instagram_sound(music: Any) -> tuple[str | None, str | None]:
    """Extract (sound_id, sound_name) from apify/instagram-scraper's musicInfo.

    On Image/Sidecar posts this is effectively empty (audio_canonical_id == "0"). On
    Reels the real metadata nests under music_info -> music_asset_info.
    """
    if not isinstance(music, dict):
        return None, None
    audio_id = music.get("audio_canonical_id")
    if audio_id in (None, "0", 0):
        audio_id = None
    name: str | None = None
    mi = music.get("music_info")
    if isinstance(mi, dict):
        asset = mi.get("music_asset_info")
        if isinstance(asset, dict):
            artist = asset.get("display_artist")
            title = asset.get("title")
            name = " - ".join(p for p in (artist, title) if p) or None
    return (str(audio_id) if audio_id is not None else None), name


def normalize_instagram(item: dict[str, Any]) -> dict[str, Any]:
    caption = item.get("caption")
    hashtags = item.get("hashtags") or _hashtags_from_caption(caption)
    hashtags = [str(h).lstrip("#") for h in hashtags]

    sound_id, sound_name = _instagram_sound(item.get("musicInfo"))

    return {
        "platform": "instagram",
        "post_id": str(_first(item, "id", "shortCode") or ""),
        "url": item.get("url"),
        # Not returned by hashtag scrapes; kept defensive in case a profile scrape adds it.
        "author_followers": _to_int(_first(item, "followersCount", "ownerFollowersCount")),
        "author_handle": item.get("ownerUsername"),
        "caption": caption,
        "hashtags": hashtags,
        "sound_id": sound_id,
        "sound_name": sound_name,
        "duration_sec": _to_float(_first(item, "videoDuration")),
        "posted_at": _parse_dt(item.get("timestamp")),
        "scraped_at": _utcnow(),
        "views": _to_int(_first(item, "videoPlayCount", "videoViewCount", "playCount", "viewCount")),
        "likes": _to_int(item.get("likesCount")),
        "comments": _to_int(item.get("commentsCount")),
        "shares": None,   # Instagram does not expose shares
        "saves": None,    # Instagram does not expose saves
        "raw": item,
    }


# --------------------------------------------------------------------------------------
# TikTok
# --------------------------------------------------------------------------------------

def _tiktok_hashtags(raw_tags: Any) -> list[str]:
    """clockworks/tiktok-scraper returns hashtags as [{"name": "tech"}, ...]."""
    tags: list[str] = []
    for h in raw_tags or []:
        if isinstance(h, dict):
            name = h.get("name") or h.get("title")
            if name:
                tags.append(str(name))
        elif h:
            tags.append(str(h).lstrip("#"))
    return tags


def normalize_tiktok(item: dict[str, Any]) -> dict[str, Any]:
    author = item.get("authorMeta") or {}
    music = item.get("musicMeta") or {}
    video = item.get("videoMeta") or {}
    caption = item.get("text")
    hashtags = _tiktok_hashtags(item.get("hashtags")) or _hashtags_from_caption(caption)
    music_id = music.get("musicId")

    return {
        "platform": "tiktok",
        "post_id": str(_first(item, "id") or ""),
        "url": item.get("webVideoUrl"),
        "author_followers": _to_int(author.get("fans")),  # TikTok DOES return followers
        "author_handle": author.get("name"),
        "caption": caption,
        "hashtags": hashtags,
        "sound_id": str(music_id) if music_id is not None else None,
        "sound_name": music.get("musicName"),
        "duration_sec": _to_float(video.get("duration")),
        "posted_at": _parse_dt(_first(item, "createTimeISO", "createTime")),
        "scraped_at": _utcnow(),
        "views": _to_int(item.get("playCount")),
        "likes": _to_int(item.get("diggCount")),
        "comments": _to_int(item.get("commentCount")),
        "shares": _to_int(item.get("shareCount")),
        "saves": _to_int(item.get("collectCount")),
        "raw": item,
    }


# --------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------

_NORMALIZERS = {
    "instagram": normalize_instagram,
    "tiktok": normalize_tiktok,
}


def normalize(platform: str, item: dict[str, Any]) -> dict[str, Any]:
    """Normalize one raw item for the given platform into the unified schema."""
    try:
        fn = _NORMALIZERS[platform]
    except KeyError:
        raise ValueError(f"No normalizer for platform {platform!r}; have {sorted(_NORMALIZERS)}")
    row = fn(item)
    # Guarantee the schema contract: exactly SCHEMA_FIELDS, every key present.
    missing = [f for f in SCHEMA_FIELDS if f not in row]
    if missing:
        raise AssertionError(f"normalize({platform}) produced row missing fields: {missing}")
    return row


def normalize_many(platform: str, items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [normalize(platform, it) for it in items]
