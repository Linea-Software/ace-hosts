"""Lightweight, privacy-conscious SQLite run report for category crawlers.

Stores hostnames, outcomes, and bounded verification metadata — never full URLs,
query strings, response bodies, cookies, or authentication headers.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import cast

from ace_discovery_core.profile import CandidateRecord

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE metadata (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE outcomes (
    outcome TEXT PRIMARY KEY,
    count INTEGER NOT NULL
);
CREATE TABLE candidates (
    hostname TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    review_eligible INTEGER NOT NULL CHECK (review_eligible IN (0, 1)),
    homepage_verified INTEGER NOT NULL CHECK (homepage_verified IN (0, 1)),
    verified_pages INTEGER NOT NULL,
    distinct_titles INTEGER NOT NULL,
    reason TEXT NOT NULL,
    signals_json TEXT NOT NULL
);
CREATE INDEX candidates_eligible ON candidates(review_eligible, verified_pages DESC);
"""


def write_category_report(
    path: Path,
    *,
    candidates: Iterable[CandidateRecord],
    stats: dict[str, object],
) -> None:
    """Atomically write a fresh per-run SQLite report for a category crawler."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(_SCHEMA)
        with conn:
            metadata = {
                "schema_version": SCHEMA_VERSION,
                "generated_at_unix": time.time(),
                "stats": stats,
            }
            for key, value in metadata.items():
                conn.execute(
                    "INSERT INTO metadata(key, value_json) VALUES(?, ?)",
                    (key, json.dumps(value, ensure_ascii=False, sort_keys=True)),
                )
            raw_outcomes = stats.get("outcomes")
            if isinstance(raw_outcomes, dict):
                typed_outcomes = cast(dict[object, object], raw_outcomes)
                conn.executemany(
                    "INSERT INTO outcomes(outcome, count) VALUES(?, ?)",
                    (
                        (str(name), count)
                        for name, count in sorted(typed_outcomes.items(), key=lambda kv: str(kv[0]))
                        if type(count) is int
                    ),
                )
            conn.executemany(
                "INSERT INTO candidates("
                + "hostname, category, review_eligible, homepage_verified, "
                + "verified_pages, distinct_titles, reason, signals_json"
                + ") VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        item.hostname,
                        item.category,
                        int(item.review_eligible),
                        int(item.homepage_verified),
                        item.verified_pages,
                        item.distinct_titles,
                        item.reason,
                        json.dumps(sorted(set(item.signals)), ensure_ascii=False),
                    )
                    for item in candidates
                ),
            )
    finally:
        conn.close()
    tmp_path.replace(path)


def _as_int(value: object, default: int = 0) -> int:
    return value if type(value) is int else default


def _as_float(value: object, default: float = 0.0) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def render_category_report_markdown(path: Path) -> str:
    """Render a concise Markdown summary from a category crawler SQLite report."""
    size_kib = path.stat().st_size / 1024.0
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        stats_row = cast(
            tuple[str] | None,
            db.execute("SELECT value_json FROM metadata WHERE key='stats'").fetchone(),
        )
        raw_stats: object = json.loads(stats_row[0]) if stats_row else None
        stats = cast(dict[str, object], raw_stats) if isinstance(raw_stats, dict) else {}
        category = str(stats.get("category") or "unknown")
        requests = _as_int(stats.get("requests"))
        duration = _as_float(stats.get("duration_seconds"))
        rps = _as_float(stats.get("requests_per_second"))
        if rps <= 0 and duration > 0:
            rps = requests / duration
        total_candidates = _as_int(stats.get("candidates"))
        review_eligible = _as_int(stats.get("review_eligible"))
        seed_dir_queued = _as_int(stats.get("seed_dir_hosts_queued"))
        raw_funnel = stats.get("funnel")
        funnel = cast(dict[str, object], raw_funnel) if isinstance(raw_funnel, dict) else {}

        outcome_rows = cast(
            list[tuple[str, int]],
            db.execute("SELECT outcome, count FROM outcomes ORDER BY count DESC, outcome").fetchall(),
        )
        top_candidates = cast(
            list[tuple[str, int, int, int, int, str]],
            db.execute(
                "SELECT hostname, review_eligible, homepage_verified, "
                + "verified_pages, distinct_titles, reason "
                + "FROM candidates "
                + "ORDER BY review_eligible DESC, verified_pages DESC, distinct_titles DESC, hostname "
                + "LIMIT 20"
            ).fetchall(),
        )

        lines: list[str] = [
            f"# {category} Discovery Report",
            "",
            f"- **Report DB size:** {size_kib:.1f} KiB",
            f"- **Duration:** {duration:.2f} s",
            f"- **Requests:** {requests} ({rps:.2f} req/s)",
            f"- **Candidates:** {total_candidates} (review-eligible: **{review_eligible}**)",
        ]
        if seed_dir_queued:
            lines.append(f"- **Seed-dir leads queued:** {seed_dir_queued}")
        if funnel:
            lines.extend([
                "",
                "## Current-Run Funnel",
                "",
                "| Stage | Count |",
                "| --- | ---: |",
                f"| Attempted Hosts | {_as_int(funnel.get('attempted_hosts'))} |",
                f"| Homepages Checked | {_as_int(funnel.get('homepage_checked_hosts'))} |",
                f"| Homepages Verified | {_as_int(funnel.get('homepage_verified_hosts'))} |",
                f"| Content Checked Hosts | {_as_int(funnel.get('content_checked_hosts'))} |",
                f"| Content Verified Hosts | {_as_int(funnel.get('content_verified_hosts'))} |",
                f"| Sitemap Links Queued | {_as_int(funnel.get('sitemap_links_queued'))} |",
                f"| Search Leads Queued | {_as_int(funnel.get('search_leads_queued'))} |",
            ])
        lines.extend([
            "",
            "## Outcomes",
            "",
            "| Outcome | Count |",
            "| --- | ---: |",
        ])
        for outcome, count in outcome_rows:
            lines.append(f"| {outcome} | {count} |")

        if top_candidates:
            lines.extend([
                "",
                "## Top Candidates",
                "",
                "| Hostname | Eligible | Homepage | Pages | Titles | Reason |",
                "| --- | --- | --- | ---: | ---: | --- |",
            ])
            for host, eligible, hp, pages, titles, reason in top_candidates:
                lines.append(
                    f"| {host} | {'yes' if eligible else 'no'} | {'yes' if hp else 'no'} "
                    + f"| {pages} | {titles} | {reason} |"
                )

        lines.append("")
        return "\n".join(lines)
    finally:
        db.close()
