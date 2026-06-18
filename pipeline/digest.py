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

from pipeline.db import top_posts

logger = logging.getLogger(__name__)

# CSV/HTML column order (label -> key in the display row).
_COLUMNS: list[tuple[str, str]] = [
    ("rank", "rank"),
    ("handle", "handle"),
    ("platform", "platform"),
    ("score", "score"),
    ("views_per_follower", "views_per_follower"),
    ("velocity", "velocity"),
    ("views", "views"),
    ("relevance", "relevance"),
    ("sound", "sound"),
    ("url", "url"),
    ("caption", "caption"),
]

_HTML_TEMPLATE = Template(
    """<!doctype html>
<html><head><meta charset="utf-8"><title>Viral digest {{ stamp }}</title>
<style>
 body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1a1a1a}
 h1{font-size:20px} .meta{color:#666;font-size:13px;margin-bottom:16px}
 table{border-collapse:collapse;width:100%;font-size:13px}
 th,td{border:1px solid #e0e0e0;padding:6px 8px;text-align:left;vertical-align:top}
 th{background:#fafafa} tr:nth-child(even){background:#fcfcfc}
 .num{text-align:right;font-variant-numeric:tabular-nums} .cap{max-width:420px;color:#333}
</style></head><body>
<h1>Viral content digest</h1>
<div class="meta">{{ stamp }} · {{ rows|length }} posts · ranked by composite score</div>
<table><thead><tr>
 <th class="num">#</th><th>handle</th><th>platform</th><th class="num">score</th>
 <th class="num">views/follower</th><th class="num">velocity</th><th class="num">views</th>
 <th class="num">relevance</th><th>sound</th><th>link</th><th>caption</th>
</tr></thead><tbody>
{% for r in rows %}<tr>
 <td class="num">{{ r.rank }}</td><td>{{ r.handle }}</td><td>{{ r.platform }}</td>
 <td class="num">{{ "%.3f"|format(r.score) }}</td>
 <td class="num">{{ "%.2f"|format(r.views_per_follower) if r.views_per_follower is not none else "—" }}</td>
 <td class="num">{{ "%.1f"|format(r.velocity) if r.velocity is not none else "—" }}</td>
 <td class="num">{{ "{:,}".format(r.views) if r.views is not none else "—" }}</td>
 <td class="num">{{ "%.2f"|format(r.relevance) }}</td>
 <td>{{ r.sound }}</td>
 <td>{% if r.url %}<a href="{{ r.url }}" target="_blank" rel="noopener">link</a>{% endif %}</td>
 <td class="cap">{{ r.caption }}</td>
</tr>{% endfor %}
</tbody></table>
{% if not rows %}<p><em>No scored posts matched the digest criteria.</em></p>{% endif %}
</body></html>
""",
    autoescape=True,
)


def _caption_snippet(caption: Any, limit: int = 160) -> str:
    if not caption:
        return ""
    flat = " ".join(str(caption).split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _display_row(row: dict[str, Any], rank: int) -> dict[str, Any]:
    vpf = row.get("views_per_follower")
    vel = row.get("velocity")
    return {
        "rank": rank,
        "handle": row.get("author_handle") or "",
        "platform": row.get("platform") or "",
        "score": float(row.get("composite_score") or 0.0),
        "views_per_follower": None if vpf is None else round(float(vpf), 2),
        "velocity": None if vel is None else round(float(vel), 1),
        "views": row.get("views"),
        "relevance": float(row.get("relevance") or 0.0),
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


def slack_message(display_rows: list[dict[str, Any]], slack_top_n: int, total: int) -> str:
    """Compact Slack text: a headline + one line per top pick. Posts with a real
    views/follower number show it (the outlier signal); others fall back to the score."""
    shown = display_rows[:slack_top_n]
    lines = [f"🔥 *Viral digest* — top {len(shown)} of {total}", ""]
    for r in shown:
        if r["views_per_follower"] is not None:
            metric = f"{r['views_per_follower']:.1f}× v/f"
        else:
            metric = f"score {r['score']:.2f}"
        link = r["url"] or ""
        lines.append(f"{r['rank']}. {r['handle']} ({r['platform']}) · {metric} · {link}")
    remaining = total - len(shown)
    if remaining > 0:
        lines += ["", f"_…and {remaining} more · full report in out/_"]
    return "\n".join(lines)


def _post_slack(display_rows: list[dict[str, Any]], webhook_url: str, slack_top_n: int, total: int) -> None:
    # unfurl_*: false keeps the message small — links stay as plain text, no preview cards.
    payload = {
        "text": slack_message(display_rows, slack_top_n, total),
        "unfurl_links": False,
        "unfurl_media": False,
    }
    resp = requests.post(webhook_url, json=payload, timeout=10)
    resp.raise_for_status()


def build_digest(engine, cfg, now: datetime | None = None) -> dict[str, Any]:
    """Write CSV + HTML digests (and optionally post to Slack). Returns a summary dict."""
    dcfg = cfg.digest
    top_n = int(dcfg.get("top_n", 20))
    slack_top_n = int(dcfg.get("slack_top_n", 5))
    min_relevance = float(cfg.scoring.get("min_relevance", 0.0) or 0.0)
    out_dir = Path(dcfg.get("output_dir", "out"))
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = top_posts(engine, top_n=top_n, min_relevance=min_relevance)
    display_rows = [_display_row(r, i + 1) for i, r in enumerate(rows)]

    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d_%H%M%S")
    csv_path = out_dir / f"digest_{stamp}.csv"
    html_path = out_dir / f"digest_{stamp}.html"

    _write_csv(display_rows, csv_path)
    html_path.write_text(_HTML_TEMPLATE.render(rows=display_rows, stamp=stamp), encoding="utf-8")
    logger.info("Digest: %d post(s) -> %s, %s", len(display_rows), csv_path, html_path)

    slack_posted = False
    if cfg.slack_webhook_url and display_rows:
        try:
            _post_slack(display_rows, cfg.slack_webhook_url, slack_top_n, len(display_rows))
            slack_posted = True
            logger.info("Digest: posted top %d to Slack", min(slack_top_n, len(display_rows)))
        except Exception as exc:  # noqa: BLE001 - Slack is best-effort, never fatal
            logger.error("Slack post failed (continuing): %s", exc)

    return {
        "rows": len(display_rows),
        "csv": str(csv_path),
        "html": str(html_path),
        "slack_posted": slack_posted,
    }
