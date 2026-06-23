"""Digest (plan.md §10): render the top-N scored posts to CSV + HTML; optional Slack.

Pulls rows via db.top_posts (score desc, relevance ≥ threshold), writes a CSV and a
readable HTML table into a gitignored output dir. Slack is deferred in v1: the push only
happens when SLACK_WEBHOOK_URL is set — otherwise the files are written with no error.
"""

from __future__ import annotations

import csv
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from jinja2 import Template

from pipeline.db import sleeper_posts, top_posts

logger = logging.getLogger(__name__)

# Per-platform digest metadata: (display label, Slack emoji). Drives the split digests.
PLATFORM_META: dict[str, tuple[str, str]] = {
    "tiktok": ("TikTok", "🎵"),
    "instagram": ("Instagram", "📸"),
}

# CSV column order (label -> key in the display row). The CSV is the full breakdown.
_COLUMNS: list[tuple[str, str]] = [
    ("rank", "rank"),
    ("hook", "hook"),
    ("handle", "handle"),
    ("platform", "platform"),
    ("posted_at", "posted_at"),
    ("age_days", "age_days"),
    ("score", "score"),
    ("reach_rate", "reach_rate"),
    ("shareability", "shareability"),
    ("engagement_velocity", "velocity"),
    ("engagement_rate", "engagement_rate"),
    ("views_per_follower", "views_per_follower"),
    ("relevance", "relevance"),
    ("recency", "recency"),
    ("views", "views"),
    ("engagement", "engagement"),
    ("sound", "sound"),
    ("url", "url"),
    ("caption", "caption"),
]

_HTML_TEMPLATE = Template(
    """<!doctype html>
<html><head><meta charset="utf-8"><title>Viral digest {{ stamp }}</title>
<style>
 body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1a1a1a}
 h1{font-size:20px} h2{font-size:16px;margin-top:28px} .meta{color:#666;font-size:13px;margin-bottom:12px}
 table{border-collapse:collapse;width:100%;font-size:13px}
 th,td{border:1px solid #e0e0e0;padding:6px 8px;text-align:left;vertical-align:top}
 th{background:#fafafa} tr:nth-child(even){background:#fcfcfc}
 .num{text-align:right;font-variant-numeric:tabular-nums}
 .hook{max-width:380px;font-weight:600;color:#111}
</style></head><body>
<h1>{{ title }}</h1>
<div class="meta">{{ stamp }} · {{ rows|length }} recent posts (last {{ window_days }}d) · ranked by composite virality</div>
<table><thead><tr>
 <th class="num">#</th><th>hook</th><th>handle</th><th>plat</th><th class="num">age</th>
 <th class="num">score</th><th class="num">reach/day</th><th class="num">shares</th>
 <th class="num">vel/hr</th><th class="num">eng</th><th class="num">rel</th><th>sound</th><th>link</th>
</tr></thead><tbody>
{% for r in rows %}<tr>
 <td class="num">{{ r.rank }}</td>
 <td class="hook">{{ r.hook }}</td>
 <td>{{ r.handle }}</td><td>{{ r.platform }}</td>
 <td class="num">{{ r.age_days if r.age_days is not none else "?" }}d</td>
 <td class="num">{{ "%.3f"|format(r.score) }}</td>
 <td class="num">{{ "%.1f"|format(r.reach_rate) if r.reach_rate is not none else "—" }}</td>
 <td class="num">{{ "%.1f%%"|format(r.shareability * 100) if r.shareability is not none else "—" }}</td>
 <td class="num">{{ "%.0f"|format(r.velocity) if r.velocity is not none else "—" }}</td>
 <td class="num">{{ "%.1f%%"|format(r.engagement_rate * 100) if r.engagement_rate is not none else "—" }}</td>
 <td class="num">{{ "%.2f"|format(r.relevance) }}</td>
 <td>{{ r.sound }}</td>
 <td>{% if r.url %}<a href="{{ r.url }}" target="_blank" rel="noopener">link</a>{% endif %}</td>
</tr>{% endfor %}
</tbody></table>
{% if not rows %}<p><em>No recent posts matched the digest criteria.</em></p>{% endif %}
{% if sleepers %}
<h2>💤 Sleeper picks — older standouts</h2>
<div class="meta">Exceptional all-time reach, posted more than {{ window_days }} days ago — not recent, but worth studying.</div>
<table><thead><tr>
 <th>hook</th><th>handle</th><th>plat</th><th class="num">posted</th><th class="num">views/follower</th><th>link</th>
</tr></thead><tbody>
{% for r in sleepers %}<tr>
 <td class="hook">{{ r.hook }}</td><td>{{ r.handle }}</td><td>{{ r.platform }}</td>
 <td class="num">{{ r.posted_at }}</td>
 <td class="num">{{ "%.1f"|format(r.views_per_follower) if r.views_per_follower is not none else "—" }}×</td>
 <td>{% if r.url %}<a href="{{ r.url }}" target="_blank" rel="noopener">link</a>{% endif %}</td>
</tr>{% endfor %}
</tbody></table>
{% endif %}
</body></html>
""",
    autoescape=True,
)


def _clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _caption_snippet(caption: Any, limit: int = 200) -> str:
    return _clip(caption, limit)


def _hook(caption: Any, limit: int = 90) -> str:
    """The opening line/sentence of the caption — what you'd study and adapt."""
    if not caption:
        return ""
    first = str(caption).strip().splitlines()[0]
    return _clip(first, limit)


def _human(n: Any) -> str:
    """Compact human number: 12345 -> '12.3k', 2_100_000 -> '2.1m'."""
    if n is None:
        return "—"
    n = float(n)
    if abs(n) >= 1e6:
        return f"{n / 1e6:.1f}m"
    if abs(n) >= 1e3:
        return f"{n / 1e3:.1f}k"
    return f"{int(n)}"


def _why(d: dict[str, Any]) -> str:
    """Compact 'why it's here' — leads with raw success (engagement), then top signals."""
    parts: list[str] = [f"👍 {_human(d.get('engagement'))}"]
    if d.get("reach_rate") is not None:
        parts.append(f"reach {d['reach_rate']:.1f}×/day")
    if d.get("shareability") is not None:
        parts.append(f"shares {d['shareability'] * 100:.1f}%")
    if d.get("velocity") is not None:
        parts.append(f"vel {d['velocity']:.0f}/hr")
    parts.append(f"rel {d['relevance']:.2f}")
    return " · ".join(parts[:4])


def _num(v: Any, ndigits: int) -> float | None:
    return None if v is None else round(float(v), ndigits)


def _display_row(row: dict[str, Any], rank: int, now: datetime) -> dict[str, Any]:
    posted_at = row.get("posted_at")
    age_days = (now - posted_at).days if posted_at is not None else None
    engagement = (row.get("likes") or 0) + (row.get("comments") or 0) \
        + (row.get("shares") or 0) + (row.get("saves") or 0)
    return {
        "rank": rank,
        "hook": _hook(row.get("caption")),
        "handle": row.get("author_handle") or "",
        "platform": row.get("platform") or "",
        "score": float(row.get("composite_score") or 0.0),
        "engagement": engagement,
        "posted_at": posted_at.strftime("%Y-%m-%d") if posted_at is not None else "",
        "age_days": age_days,
        "reach_rate": _num(row.get("reach_rate"), 2),
        "shareability": _num(row.get("shareability"), 4),
        "velocity": _num(row.get("velocity"), 1),
        "engagement_rate": _num(row.get("engagement_rate"), 4),
        "views_per_follower": _num(row.get("views_per_follower"), 2),
        "relevance": float(row.get("relevance") or 0.0),
        "recency": _num(row.get("recency_weight"), 3),
        "views": row.get("views"),
        "sound": row.get("sound_name") or "",
        "url": row.get("url") or "",
        "caption": _caption_snippet(row.get("caption")),
    }


def _write_csv(display_rows: list[dict[str, Any]], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([label for label, _ in _COLUMNS])
        for r in display_rows:
            writer.writerow([r.get(key, "") for _, key in _COLUMNS])


def slack_message(
    display_rows: list[dict[str, Any]],
    slack_top_n: int,
    total: int,
    window_days: int,
    title: str,
    emoji: str = "🔥",
) -> str:
    """Compact, single-platform Slack text: a titled headline + a hook-led one-liner per
    pick (hook + age + score + why + link). One message per platform."""
    shown = display_rows[:slack_top_n]
    lines = [f"{emoji} *{title}* — top {len(shown)} of {total} (last {window_days}d)", ""]
    for r in shown:
        hook = _clip(r["hook"] or r["handle"], 60)
        age = f"{r['age_days']}d" if r["age_days"] is not None else "?"
        link = r["url"] or ""
        lines.append(
            f'{r["rank"]}. 🪝 "{hook}" — @{r["handle"]} ({age}) · '
            f'{r["score"]:.2f} · {_why(r)} · {link}'
        )
    remaining = total - len(shown)
    if remaining > 0:
        lines.append(f"_…and {remaining} more in the full report_")
    return "\n".join(lines)


def _post_slack(
    display_rows: list[dict[str, Any]],
    webhook_url: str,
    slack_top_n: int,
    total: int,
    window_days: int,
    title: str,
    emoji: str,
) -> None:
    # unfurl_*: false keeps the message small — links stay as plain text, no preview cards.
    payload = {
        "text": slack_message(display_rows, slack_top_n, total, window_days, title, emoji),
        "unfurl_links": False,
        "unfurl_media": False,
    }
    resp = requests.post(webhook_url, json=payload, timeout=10)
    resp.raise_for_status()


def build_digest(engine, cfg, now: datetime | None = None) -> dict[str, Any]:
    """Build a SEPARATE digest per platform (TikTok, Instagram): per-platform CSV + HTML,
    and one Slack message each (top `slack_top_n` most viral). Splitting keeps each platform
    ranked on its own terms — useful while Instagram hashtag data is low-quality.

    Returns {"platforms": {platform: {rows, sleepers, csv, html, slack_posted}}}."""
    dcfg = cfg.digest
    scoring = cfg.scoring
    top_n = int(dcfg.get("top_n", 20))
    slack_top_n = int(dcfg.get("slack_top_n", 5))
    window_days = int(dcfg.get("window_days", 14))
    sleeper_count = int(dcfg.get("sleeper_count", 3))
    sleeper_min_reach = float(dcfg.get("sleeper_min_reach", 10))

    # Fit gate: require ≥ min_keyword_matches (as a relevance fraction over the current
    # keyword count) AND at least min_relevance.
    min_relevance = float(scoring.get("min_relevance", 0.0) or 0.0)
    min_matches = int(scoring.get("min_keyword_matches", 0) or 0)
    n_keywords = max(len(cfg.niche_keywords), 1)
    if min_matches:
        min_relevance = max(min_relevance, min_matches / n_keywords)
    # Success floor.
    min_engagement = int(scoring.get("min_engagement", 0) or 0)
    min_views = int(scoring.get("min_views", 0) or 0)

    out_dir = Path(dcfg.get("output_dir", "out"))
    out_dir.mkdir(parents=True, exist_ok=True)

    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    stamp = now_dt.strftime("%Y%m%d_%H%M%S")

    platforms = dcfg.get("platforms") or ["tiktok", "instagram"]
    out: dict[str, Any] = {}

    for platform in platforms:
        label, emoji = PLATFORM_META.get(platform, (platform.title(), "🔥"))

        rows = top_posts(engine, top_n=top_n, posted_within_days=window_days,
                         min_relevance=min_relevance, min_engagement=min_engagement,
                         min_views=min_views, platform=platform, now=now_dt)
        display_rows = [_display_row(r, i + 1, now_dt) for i, r in enumerate(rows)]

        sleeper_raw = sleeper_posts(engine, older_than_days=window_days, limit=sleeper_count,
                                    min_reach=sleeper_min_reach, platform=platform, now=now_dt)
        sleepers = [_display_row(r, i + 1, now_dt) for i, r in enumerate(sleeper_raw)]

        csv_path = out_dir / f"digest_{platform}_{stamp}.csv"
        html_path = out_dir / f"digest_{platform}_{stamp}.html"
        _write_csv(display_rows, csv_path)
        html_path.write_text(
            _HTML_TEMPLATE.render(rows=display_rows, sleepers=sleepers, stamp=stamp,
                                  window_days=window_days, title=f"{label} — viral digest"),
            encoding="utf-8",
        )

        slack_posted = False
        if cfg.slack_webhook_url and display_rows:
            try:
                _post_slack(display_rows, cfg.slack_webhook_url, slack_top_n, len(display_rows),
                            window_days, f"{label} — most viral", emoji)
                slack_posted = True
            except Exception as exc:  # noqa: BLE001 - Slack is best-effort, never fatal
                logger.error("Slack post failed for %s (continuing): %s", platform, exc)

        logger.info("Digest[%s]: %d recent + %d sleeper -> %s, %s (slack=%s)",
                    platform, len(display_rows), len(sleepers), csv_path, html_path, slack_posted)
        out[platform] = {
            "rows": len(display_rows),
            "sleepers": len(sleepers),
            "csv": str(csv_path),
            "html": str(html_path),
            "slack_posted": slack_posted,
        }

    return {"platforms": out}
