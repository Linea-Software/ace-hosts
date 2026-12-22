"""Lightweight persistent SQLite frontier for category discovery crawlers."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from ace_discovery_core.domain import safe_hostname
from ace_discovery_core.net import MAX_ROBOTS, normalize_url
from ace_discovery_core.policy import public_crawl_url
from ace_discovery_core.profile import CandidateRecord
from ace_discovery_core.robots import ROBOTS_CACHE_TABLE_SQL, RobotsCacheEntry

_LONG_BACKOFF_ERRORS = frozenset({
    "access denied", "robots denied or unavailable", "robots-access-denied",
})
_PERMANENT_ERRORS = frozenset({
    "robots-dns-error", "robots-tls-error", "robots-invalid-content",
    "robots-pacing-exceeds-budget", "http-404", "http-410",
    "not HTML", "unsafe-redirect", "redirect-loop",
})


@dataclass(frozen=True)
class FrontierItem:
    url: str
    host: str
    depth: int
    source: str
    kind: str


def _retry_delay(error: str, attempts: int) -> float:
    if not error or error in _LONG_BACKOFF_ERRORS:
        return 30 * 86400
    multiplier = float(1 << min(max(attempts, 0), 3))
    if error in _PERMANENT_ERRORS:
        return 7 * 86400 * multiplier
    return 86400 * multiplier


class CategoryFrontier:
    """Thread-affine SQLite frontier with interleaved host claiming."""

    def __init__(self, path: Path, *, category: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.category: str = category
        self.conn: sqlite3.Connection = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS frontier (
                url TEXT PRIMARY KEY,
                host TEXT NOT NULL,
                depth INTEGER NOT NULL,
                priority INTEGER NOT NULL,
                source TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT NOT NULL DEFAULT '',
                last_checked REAL NOT NULL DEFAULT 0,
                next_check REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS frontier_due
                ON frontier(status, next_check, priority DESC, depth);
            CREATE TABLE IF NOT EXISTS host_evidence (
                host TEXT NOT NULL,
                url TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                reason TEXT NOT NULL,
                signals_json TEXT NOT NULL,
                checked_at REAL NOT NULL,
                PRIMARY KEY (host, url)
            );
            CREATE INDEX IF NOT EXISTS host_evidence_kind
                ON host_evidence(host, kind);
            CREATE TABLE IF NOT EXISTS run_state (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            );
        """ + ROBOTS_CACHE_TABLE_SQL)
        self.conn.execute("UPDATE frontier SET status='pending' WHERE status='inflight'")
        self.conn.commit()
        self._skip_hosts: set[str] = set()
        self._claimed_per_host: dict[str, int] = {}

    def load_robots_cache(self, now: float | None = None) -> list[RobotsCacheEntry]:
        cutoff = time.time() if now is None else now
        with self.conn:
            self.conn.execute("DELETE FROM robots_cache WHERE expires_at<=?", (cutoff,))
        rows = cast(
            list[tuple[str, str, str, str, float, str, float]],
            self.conn.execute(
                "SELECT host, status, body, failure, delay, redirect_target, expires_at "
                + "FROM robots_cache WHERE expires_at>?",
                (cutoff,),
            ).fetchall(),
        )
        return [
            RobotsCacheEntry(host, status, body, failure, delay, redirect_target, expires_at)
            for host, status, body, failure, delay, redirect_target, expires_at in rows
        ]

    def save_robots_cache(self, entries: Iterable[RobotsCacheEntry]) -> None:
        batch = [
            (
                entry.host,
                entry.status,
                entry.body[:MAX_ROBOTS],
                entry.failure[:120],
                float(entry.delay),
                entry.redirect_target[:500],
                float(entry.expires_at),
            )
            for entry in entries
        ]
        if not batch:
            return
        with self.conn:
            self.conn.executemany(
                "INSERT INTO robots_cache("
                + "host, status, body, failure, delay, redirect_target, expires_at"
                + ") VALUES (?, ?, ?, ?, ?, ?, ?) "
                + "ON CONFLICT(host) DO UPDATE SET "
                + "status=excluded.status, body=excluded.body, failure=excluded.failure, "
                + "delay=excluded.delay, redirect_target=excluded.redirect_target, "
                + "expires_at=excluded.expires_at",
                batch,
            )

    def search_cursor(self) -> int:
        row = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='search_cursor'"
            ).fetchone(),
        )
        return int(row[0]) if row else 0

    def advance_search_cursor(self, count: int) -> None:
        if count <= 0:
            return
        with self.conn:
            self.conn.execute(
                "INSERT INTO run_state(key, value) VALUES('search_cursor', ?) "
                + "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
                (count,),
            )

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    def register_skip_hosts(self, hosts: Collection[str]) -> None:
        self._skip_hosts.update(hosts)

    def is_skipped(self, host: str) -> bool:
        return host in self._skip_hosts

    def add(
        self,
        url: str,
        *,
        depth: int,
        source: str,
        kind: str = "lead",
        priority: int = 20,
    ) -> bool:
        normalized = normalize_url(url)
        if normalized is None or depth > 5 or not public_crawl_url(normalized):
            return False
        host = urlsplit(normalized).hostname
        if not host or (kind != "directory" and not safe_hostname(host)):
            return False
        if kind != "directory" and host in self._skip_hosts:
            return False
        with self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO frontier(url, host, depth, priority, source, kind) "
                + "VALUES (?, ?, ?, ?, ?, ?)",
                (normalized, host, depth, priority, source[:200], kind),
            )
        return cursor.rowcount > 0

    def claim(
        self,
        limit: int,
        max_pages_domain: int,
        *,
        active_hosts: Collection[str] = (),
    ) -> list[FrontierItem]:
        if limit <= 0 or max_pages_domain <= 0:
            return []
        now = time.time()
        blocked = set(active_hosts) | self._skip_hosts
        exhausted = {
            host for host, count in self._claimed_per_host.items()
            if count >= max_pages_domain
        }
        blocked.update(exhausted)
        rows = cast(
            list[tuple[str, str, int, str, str]],
            self.conn.execute(
                "SELECT url, host, depth, source, kind FROM frontier "
                + "WHERE (status='pending' OR (status IN ('done','failed') AND next_check <= ?)) "
                + "ORDER BY priority DESC, depth, url LIMIT ?",
                (now, max(limit * 16, 64)),
            ).fetchall(),
        )
        chosen: list[FrontierItem] = []
        with self.conn:
            for url, host, depth, source, kind in rows:
                if host in blocked:
                    continue
                chosen.append(FrontierItem(url, host, depth, source, kind))
                blocked.add(host)
                self._claimed_per_host[host] = self._claimed_per_host.get(host, 0) + 1
                self.conn.execute(
                    "UPDATE frontier SET status='inflight' WHERE url=?", (url,)
                )
                if len(chosen) >= limit:
                    break
        return chosen

    def complete(self, item: FrontierItem, error: str = "") -> None:
        if error == "budget-exhausted":
            with self.conn:
                self.conn.execute(
                    "UPDATE frontier SET status='pending', error='' WHERE url=?",
                    (item.url,),
                )
            return
        now = time.time()
        row = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT attempts FROM frontier WHERE url=?", (item.url,)
            ).fetchone(),
        )
        attempts = (row[0] if row else 0) + 1
        delay = _retry_delay(error, attempts)
        with self.conn:
            self.conn.execute(
                "UPDATE frontier SET status=?, error=?, last_checked=?, "
                + "next_check=?, attempts=? WHERE url=?",
                ("failed" if error else "done", error[:240], now, now + delay, attempts, item.url),
            )

    def record_evidence(
        self,
        *,
        host: str,
        url: str,
        kind: str,
        title: str,
        reason: str,
        signals: tuple[str, ...],
    ) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO host_evidence(host, url, kind, title, reason, signals_json, checked_at) "
                + "VALUES (?, ?, ?, ?, ?, ?, ?) "
                + "ON CONFLICT(host, url) DO UPDATE SET "
                + "kind=excluded.kind, title=excluded.title, reason=excluded.reason, "
                + "signals_json=excluded.signals_json, checked_at=excluded.checked_at",
                (host, url, kind, title[:200], reason[:120], json.dumps(list(signals)), time.time()),
            )

    def clear_evidence(self, host: str, url: str) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM host_evidence WHERE host=? AND url=?", (host, url)
            )

    def homepage_verified(self, host: str) -> bool:
        row = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT 1 FROM host_evidence WHERE host=? AND kind='homepage' LIMIT 1",
                (host,),
            ).fetchone(),
        )
        return row is not None

    def candidates(self) -> list[CandidateRecord]:
        rows = cast(
            list[tuple[str, str, str, str, str, str]],
            self.conn.execute(
                "SELECT host, url, kind, title, reason, signals_json FROM host_evidence "
                + "ORDER BY host, kind, url"
            ).fetchall(),
        )
        grouped: dict[str, list[tuple[str, str, str, str, tuple[str, ...]]]] = {}
        for host, url, kind, title, reason, sig_json in rows:
            raw = cast(list[object], json.loads(sig_json))
            sigs = tuple(str(item) for item in raw)
            grouped.setdefault(host, []).append((url, kind, title, reason, sigs))
        records: list[CandidateRecord] = []
        for host, items in sorted(grouped.items()):
            if host in self._skip_hosts or not safe_hostname(host):
                continue
            homepage_ok = any(kind == "homepage" for _, kind, _, _, _ in items)
            pages = [item for item in items if item[1] == "content"]
            titles = {title.strip().casefold() for _, _, title, _, _ in pages if len(title.strip()) >= 6}
            eligible = homepage_ok and len(pages) >= 2 and len(titles) >= 2
            signals = tuple(sorted({sig for _, _, _, _, sigs in items for sig in sigs}))
            reason = (
                "verified_homepage_and_two_pages" if eligible
                else "missing_verified_homepage" if not homepage_ok
                else "insufficient_verified_content_pages"
            )
            records.append(CandidateRecord(
                hostname=host,
                category=self.category,
                review_eligible=eligible,
                homepage_verified=homepage_ok,
                verified_pages=len(pages),
                distinct_titles=len(titles),
                reason=reason,
                evidence_urls=tuple(url for url, _, _, _, _ in items[:6]),
                signals=signals,
            ))
        return records
