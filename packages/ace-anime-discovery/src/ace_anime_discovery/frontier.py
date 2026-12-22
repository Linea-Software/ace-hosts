"""Persistent SQLite crawl frontier, host-fair scheduler and evidence store.

All state mutations happen on the parent thread and are committed early.
Hosts already in Pro, approved seeds, whitelist or exclusions can be registered
per run so the scheduler never spends HTTP budget re-crawling them.
"""
# pyright: reportImplicitStringConcatenation=false
from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from ace_anime_discovery.anime_crawl_policy import public_crawl_url
from ace_anime_discovery.anime_diagnostics import source_group
from ace_discovery_core.html_helpers import is_non_content_internal_url
from ace_discovery_core.net import MAX_ROBOTS
from ace_discovery_core.robots import ROBOTS_CACHE_TABLE_SQL, RobotsCacheEntry
from ace_anime_discovery.http_client import normalize_url
from ace_anime_discovery.taxonomy import CONTENT_TYPES, Evidence, is_shared, safe_hostname

logger = logging.getLogger("ace-hosts.anime-crawler")

DEFAULT_MAX_JOINED_ATTEMPTS = 600
DEFAULT_MAX_OUTBOUND_ATTEMPTS = 200

_DISCOVERY_SOURCE_CLASSES = (
    "catalog", "brave-search", "redirect", "outbound", "other",
)

_STALE_HOMEPAGE_RECHECK_SECONDS = 7 * 86400
_PRIOR_HOMEPAGE_RECHECK_SECONDS = 86400

# Permanent/dead-host failures use longer exponential backoff than transient
# server errors so dead domains do not burn every semi-weekly crawl budget.
_PERMANENT_ERRORS = frozenset({
    "robots-dns-error", "robots-tls-error", "robots-http-301", "robots-http-308",
    "redirect-other-host", "unsafe-redirect", "http-404", "http-410", "not HTML",
})
_LONG_BACKOFF_ERRORS = frozenset({
    "access denied", "robots denied or unavailable", "robots-access-denied",
})


@dataclass(frozen=True)
class CrawlPage:
    url: str
    depth: int
    source: str
    kind: str


def _scheduler_source_class(source: str) -> str:
    if source == "verification-homepage":
        return "verification-homepage"
    if source == "catalog" or source.startswith("redirect:catalog:"):
        return "catalog"
    if source == "joined-candidate" or source.startswith("redirect:joined:"):
        return "joined-candidate"
    if source.startswith("brave-search:") or source.startswith("redirect:brave-search:"):
        return "brave-search"
    if source.startswith("outbound:") or source.startswith("redirect:outbound:"):
        return "outbound"
    if source.startswith("redirect:"):
        return "redirect"
    return "other"


def redirect_source_and_priority(parent_source: str, parent_host: str) -> tuple[str, int]:
    """Derive bounded redirect source classification and priority from its parent."""
    if parent_source == "joined-candidate" or parent_source.startswith("redirect:joined:"):
        return f"redirect:joined:{parent_host}", 20
    if parent_source.startswith("outbound:") or parent_source.startswith("redirect:outbound:"):
        return f"redirect:outbound:{parent_host}", 50
    if parent_source == "catalog" or parent_source.startswith("redirect:catalog:"):
        return f"redirect:catalog:{parent_host}", 35
    if parent_source.startswith("brave-search:") or parent_source.startswith("redirect:brave-search:"):
        return f"redirect:brave-search:{parent_host}", 75
    if parent_source.startswith(("internal:", "sitemap:", "redirect:internal:")):
        return f"redirect:internal:{parent_host}", 60
    if parent_source == "verification-homepage":
        return f"redirect:verification-homepage:{parent_host}", 80
    return f"redirect:{parent_host}", 30


def _retry_delay_seconds(error: str, attempts: int) -> float:
    if not error or error in _LONG_BACKOFF_ERRORS:
        return 30 * 86400
    multiplier = float(1 << min(max(attempts, 0), 3))
    if error in _PERMANENT_ERRORS:
        return 7 * 86400 * multiplier
    return 86400 * multiplier


def _canonical_verified_pages(host: str, rows: list[tuple[str, str]]) -> tuple[int, int]:
    """Count canonical verified internal pages and distinct titles (len >= 8)."""
    pages: dict[str, set[str]] = {}
    for origin, payload in rows:
        parts = urlsplit(origin)
        if parts.scheme != "https" or parts.hostname != host or parts.path == "/":
            continue
        canonical = f"https://{host}{parts.path}"
        titles = pages.setdefault(canonical, set())
        try:
            raw_name = cast(dict[str, object], json.loads(payload)).get("name")
            if isinstance(raw_name, str) and len(raw_name.strip()) >= 8:
                titles.add(raw_name.strip().casefold())
        except ValueError:
            continue
    distinct_titles = {min(titles) for titles in pages.values() if titles}
    return len(pages), len(distinct_titles)


class Frontier:
    """All state mutations happen on the parent thread and are committed early."""

    def __init__(
        self,
        path: Path,
        *,
        max_joined_attempts: int | None = DEFAULT_MAX_JOINED_ATTEMPTS,
        max_outbound_attempts: int | None = DEFAULT_MAX_OUTBOUND_ATTEMPTS,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn: sqlite3.Connection = sqlite3.connect(path)
        self.duplicate_urls: int = 0
        self.queued_this_run: Counter[str] = Counter()
        self.enqueue_rejections: Counter[str] = Counter()
        self.queued_hosts: set[str] = set()
        self.max_joined_attempts: int | None = max_joined_attempts
        self.joined_attempts_this_run: int = 0
        self.max_outbound_attempts: int | None = max_outbound_attempts
        self.outbound_attempts_this_run: int = 0
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS frontier (
                url TEXT PRIMARY KEY, host TEXT NOT NULL, depth INTEGER NOT NULL,
                priority INTEGER NOT NULL, source TEXT NOT NULL,
                kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS frontier_pending
                ON frontier(status, priority DESC, depth);
            CREATE TABLE IF NOT EXISTS evidence (
                host TEXT NOT NULL, category TEXT NOT NULL,
                repository TEXT NOT NULL, field TEXT NOT NULL,
                origin TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(host, category, repository, field, origin)
            );
        """)
        self._migrate_schema()
        self.conn.execute("CREATE TEMP TABLE exhausted_hosts(host TEXT PRIMARY KEY)")
        self.conn.execute("CREATE TEMP TABLE claimed_batch(host TEXT PRIMARY KEY)")
        self.conn.execute("CREATE TEMP TABLE skipped_hosts(host TEXT PRIMARY KEY)")
        self._claimed_per_host: Counter[str] = Counter()
        self._skipped_hosts: set[str] = set()
        recovered = self.conn.execute(
            "UPDATE frontier SET status='pending' WHERE status='inflight'"
        ).rowcount
        self._init_scheduler()
        if recovered:
            # Interrupted requests must not be skipped by persisted keyset
            # cursors that advanced before those pages were completed.
            self.conn.execute(
                "UPDATE frontier_scheduler_cursor SET last_host='',last_due=0"
            )
            self.conn.execute(
                "DELETE FROM run_state WHERE key='frontier_scheduler_turn'"
            )
        self.conn.commit()

    def _migrate_schema(self) -> None:
        """Upgrade existing GitHub Actions cache DBs without losing discovery leads."""
        schema_rows = cast(
            list[tuple[int, str, str, int, object, int]],
            self.conn.execute("PRAGMA table_info(frontier)").fetchall(),
        )
        existing = {row[1] for row in schema_rows}
        for name, kind in (
            ("last_checked", "REAL NOT NULL DEFAULT 0"),
            ("next_check", "REAL NOT NULL DEFAULT 0"),
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in existing:
                self.conn.execute(f"ALTER TABLE frontier ADD COLUMN {name} {kind}")
        self.conn.execute(
            "UPDATE frontier SET next_check=? WHERE status IN ('done','failed') "
            "AND next_check=0",
            (time.time(),),
        )
        evidence_columns = {
            row[1] for row in cast(
                list[tuple[int, str, str, int, object, int]],
                self.conn.execute("PRAGMA table_info(evidence)").fetchall(),
            )
        }
        if "last_seen" not in evidence_columns:
            self.conn.execute(
                "ALTER TABLE evidence ADD COLUMN last_seen REAL NOT NULL DEFAULT 0"
            )
        self.conn.executescript(f"""
            CREATE INDEX IF NOT EXISTS frontier_recheck
                ON frontier(status, next_check, priority DESC);
            CREATE TABLE IF NOT EXISTS domains (
                host TEXT PRIMARY KEY, first_seen REAL NOT NULL,
                last_seen REAL NOT NULL, last_verified REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS run_state (
                key TEXT PRIMARY KEY, value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS input_fingerprints (
                key TEXT PRIMARY KEY, digest TEXT NOT NULL
            );
            {ROBOTS_CACHE_TABLE_SQL}
        """)
        version = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='outbound_policy_version'"
            ).fetchone(),
        )
        if version is None or version[0] < 2:
            with self.conn:
                removed = self.conn.execute(
                    "DELETE FROM frontier WHERE source LIKE 'outbound:%'"
                ).rowcount
                self.conn.execute("DELETE FROM evidence WHERE repository='web-link'")
                self.conn.execute(
                    "DELETE FROM domains WHERE host NOT IN (SELECT host FROM frontier)"
                )
                self.conn.execute(
                    "INSERT OR REPLACE INTO run_state(key,value) VALUES('outbound_policy_version',2)"
                )
            logger.info("crawl migration: removed %d legacy outbound leads", removed)
        policy = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='site_evidence_policy_version'"
            ).fetchone(),
        )
        if policy is None or policy[0] < 4:
            with self.conn:
                stale = self.conn.execute(
                    "DELETE FROM evidence WHERE repository IN ('site-homepage','site-internal-page')"
                ).rowcount
                self.conn.execute(
                    "UPDATE frontier SET next_check=? WHERE status='done' AND "
                    "(url = 'https://' || host || '/' OR source LIKE 'internal:%' "
                    "OR source LIKE 'sitemap:%')",
                    (time.time(),),
                )
                self.conn.execute(
                    "INSERT OR REPLACE INTO run_state(key,value) VALUES('site_evidence_policy_version',4)"
                )
            logger.info("crawl migration: invalidated %d stale site observations", stale)
        route_filter = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='internal_route_filter_version'"
            ).fetchone(),
        )
        if route_filter is None or route_filter[0] < 1:
            pending_internal = cast(
                list[tuple[str]],
                self.conn.execute(
                    "SELECT url FROM frontier WHERE status='pending' "
                    + "AND (source LIKE 'internal:%' OR source LIKE 'sitemap:%')"
                ).fetchall(),
            )
            stale_urls = [url for (url,) in pending_internal if is_non_content_internal_url(url)]
            with self.conn:
                if stale_urls:
                    self.conn.executemany(
                        "DELETE FROM frontier WHERE url=?",
                        [(url,) for url in stale_urls],
                    )
                self.conn.execute(
                    "INSERT OR REPLACE INTO run_state(key,value) "
                    + "VALUES('internal_route_filter_version',1)"
                )
            if stale_urls:
                logger.info("crawl migration: pruned %d stale non-content pending URLs", len(stale_urls))

    def _init_scheduler(self) -> None:
        """Maintain indexed queue heads per host and crawl stage."""
        column_rows = cast(
            list[tuple[int, str, str, int, object, int, int]],
            self.conn.execute("PRAGMA table_xinfo(frontier)").fetchall(),
        )
        columns = {row[1] for row in column_rows}
        if "schedule_lane" not in columns:
            self.conn.execute("""
                ALTER TABLE frontier ADD COLUMN schedule_lane INTEGER
                GENERATED ALWAYS AS (
                    CASE WHEN kind='directory' THEN 2
                         WHEN url='https://' || host || '/' THEN 0
                         ELSE 1 END
                ) VIRTUAL
            """)
        self.conn.executescript("""
            CREATE INDEX IF NOT EXISTS frontier_scheduler_pending
                ON frontier(host,status,schedule_lane,priority DESC,depth,url);
            CREATE INDEX IF NOT EXISTS frontier_scheduler_first
                ON frontier(status,schedule_lane,priority DESC,host,depth,url);
            CREATE INDEX IF NOT EXISTS frontier_scheduler_due
                ON frontier(host,next_check,url)
                WHERE status IN ('done','failed','deferred') AND next_check > 0;
            CREATE TABLE IF NOT EXISTS frontier_schedule (
                lane INTEGER NOT NULL, host TEXT NOT NULL,
                url TEXT NOT NULL, ready_at REAL NOT NULL,
                source_class TEXT NOT NULL DEFAULT 'other',
                PRIMARY KEY (lane,host)
            );
            CREATE INDEX IF NOT EXISTS frontier_schedule_due
                ON frontier_schedule(lane,ready_at,host);
            CREATE INDEX IF NOT EXISTS frontier_schedule_host
                ON frontier_schedule(host);
            CREATE TABLE IF NOT EXISTS frontier_scheduler_cursor (
                lane INTEGER PRIMARY KEY,
                last_host TEXT NOT NULL DEFAULT '',
                last_due REAL NOT NULL DEFAULT 0
            );
        """)
        head_columns = cast(
            list[tuple[int, str, str, int, object, int]],
            self.conn.execute("PRAGMA table_info(frontier_schedule)").fetchall(),
        )
        if "source_class" not in {row[1] for row in head_columns}:
            self.conn.execute(
                "ALTER TABLE frontier_schedule "
                "ADD COLUMN source_class TEXT NOT NULL DEFAULT 'other'"
            )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS frontier_schedule_class "
            "ON frontier_schedule(lane,source_class,host)"
        )
        source_sql = (
            "CASE WHEN source='verification-homepage' THEN 'verification-homepage' "
            "WHEN source='catalog' OR source LIKE 'redirect:catalog:%' THEN 'catalog' "
            "WHEN source='joined-candidate' OR source LIKE 'redirect:joined:%' THEN 'joined-candidate' "
            "WHEN source LIKE 'brave-search:%' OR source LIKE 'redirect:brave-search:%' THEN 'brave-search' "
            "WHEN source LIKE 'outbound:%' OR source LIKE 'redirect:outbound:%' THEN 'outbound' "
            "WHEN source LIKE 'redirect:%' THEN 'redirect' "
            "ELSE 'other' END"
        )

        def refresh(host: str) -> str:
            statements = [f"DELETE FROM frontier_schedule WHERE host={host}.host;"]
            for lane in (0, 1, 2):
                statements.append(f"""
                    INSERT INTO frontier_schedule(
                        lane,host,url,ready_at,source_class
                    )
                    SELECT {lane},host,url,0,{source_sql} FROM frontier
                    WHERE host={host}.host AND status='pending'
                      AND schedule_lane={lane}
                    ORDER BY priority DESC,depth,url LIMIT 1;
                """)
            statements.append(f"""
                INSERT INTO frontier_schedule(
                    lane,host,url,ready_at,source_class
                )
                SELECT 3,host,url,next_check,'recheck' FROM frontier
                WHERE host={host}.host AND status IN ('done','failed','deferred')
                  AND next_check > 0
                ORDER BY next_check,url LIMIT 1;
            """)
            return "\n".join(statements)

        self.conn.executescript(f"""
            DROP TRIGGER IF EXISTS frontier_schedule_insert;
            DROP TRIGGER IF EXISTS frontier_schedule_delete;
            DROP TRIGGER IF EXISTS frontier_schedule_update;
            DROP TRIGGER IF EXISTS frontier_schedule_rehost;
            CREATE TRIGGER frontier_schedule_insert
            AFTER INSERT ON frontier BEGIN
                {refresh("NEW")}
            END;
            CREATE TRIGGER frontier_schedule_delete
            AFTER DELETE ON frontier BEGIN
                {refresh("OLD")}
            END;
            CREATE TRIGGER frontier_schedule_update
            AFTER UPDATE OF url,host,kind,status,priority,depth,next_check
            ON frontier WHEN NEW.host=OLD.host BEGIN
                {refresh("NEW")}
            END;
            CREATE TRIGGER frontier_schedule_rehost
            AFTER UPDATE OF url,host,kind,status,priority,depth,next_check
            ON frontier WHEN NEW.host!=OLD.host BEGIN
                {refresh("OLD")}
                {refresh("NEW")}
            END;
        """)

        version = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='frontier_scheduler_version'"
            ).fetchone(),
        )
        if version is None or version[0] < 3:
            with self.conn:
                self.conn.execute("DELETE FROM frontier_schedule")
                self.conn.execute(f"""
                    INSERT INTO frontier_schedule(
                        lane,host,url,ready_at,source_class
                    )
                    SELECT lane,host,url,0,source_class FROM (
                        SELECT schedule_lane AS lane,host,url,
                            {source_sql} AS source_class,
                            ROW_NUMBER() OVER (
                                PARTITION BY schedule_lane,host
                                ORDER BY priority DESC,depth,url
                            ) AS rank
                        FROM frontier WHERE status='pending'
                    ) WHERE rank=1
                """)
                self.conn.execute("""
                    INSERT INTO frontier_schedule(
                        lane,host,url,ready_at,source_class
                    )
                    SELECT 3,host,url,next_check,'recheck' FROM (
                        SELECT host,url,next_check,
                            ROW_NUMBER() OVER (
                                PARTITION BY host ORDER BY next_check,url
                            ) AS rank
                        FROM frontier
                        WHERE status IN ('done','failed','deferred') AND next_check>0
                    ) WHERE rank=1
                """)
                self.conn.execute(
                    "INSERT OR REPLACE INTO run_state(key,value) "
                    "VALUES('frontier_scheduler_version',3)"
                )
        self.conn.executemany(
            "INSERT OR IGNORE INTO frontier_scheduler_cursor(lane) VALUES(?)",
            [(lane,) for lane in range(4)],
        )

    def load_robots_cache(self, now: float | None = None) -> list[RobotsCacheEntry]:
        """Load unexpired persisted robots.txt entries and prune expired rows."""
        cutoff = time.time() if now is None else now
        with self.conn:
            self.conn.execute("DELETE FROM robots_cache WHERE expires_at<=?", (cutoff,))
        rows = cast(
            list[tuple[str, str, str, str, float, str, float]],
            self.conn.execute(
                "SELECT host,status,body,failure,delay,redirect_target,expires_at "
                "FROM robots_cache WHERE expires_at>?",
                (cutoff,),
            ).fetchall(),
        )
        return [
            RobotsCacheEntry(host, status, body, failure, delay, redirect_target, expires_at)
            for host, status, body, failure, delay, redirect_target, expires_at in rows
        ]

    def save_robots_cache(self, entries: Iterable[RobotsCacheEntry]) -> None:
        """Persist robots.txt policy outcomes and pacing delays across runs."""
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
                "host,status,body,failure,delay,redirect_target,expires_at"
                ") VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(host) DO UPDATE SET "
                "status=excluded.status,body=excluded.body,failure=excluded.failure,"
                "delay=excluded.delay,redirect_target=excluded.redirect_target,"
                "expires_at=excluded.expires_at",
                batch,
            )

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    def register_skip_hosts(self, hosts: Collection[str]) -> None:
        """Exclude already-covered hosts (Pro, seeds, whitelist, exceptions) from claims."""
        if not hosts:
            return
        self._skipped_hosts.update(hosts)
        with self.conn:
            self.conn.executemany(
                "INSERT OR IGNORE INTO skipped_hosts(host) VALUES(?)",
                ((host,) for host in hosts),
            )

    def is_skipped(self, host: str) -> bool:
        return host in self._skipped_hosts

    def homepage_categories(self) -> dict[str, tuple[str, ...]]:
        """Load persisted topical homepage genres so multi-run content checks keep context."""
        rows = cast(
            list[tuple[str, str]],
            self.conn.execute(
                "SELECT host, category FROM evidence "
                "WHERE repository='site-homepage' AND last_seen >= ?",
                (time.time() - 180 * 86400,),
            ).fetchall(),
        )
        grouped: dict[str, set[str]] = {}
        for host, category in rows:
            if category in CONTENT_TYPES:
                grouped.setdefault(host, set()).add(category)
        return {host: tuple(sorted(cats)) for host, cats in grouped.items()}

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
        if normalized is None or depth > 6:
            self.enqueue_rejections["invalid_url_or_depth"] += 1
            return False
        if not public_crawl_url(normalized):
            self.enqueue_rejections["sensitive_url"] += 1
            return False
        host = urlsplit(normalized).hostname
        if not host or (kind != "directory" and is_shared(host)):
            self.enqueue_rejections["shared_or_invalid_host"] += 1
            return False
        if kind != "directory" and host in self._skipped_hosts:
            self.enqueue_rejections["already_covered_host"] += 1
            return False
        with self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO frontier(url,host,depth,priority,source,kind) "
                "VALUES (?,?,?,?,?,?)",
                (normalized, host, depth, priority, source[:250], kind),
            )
            self.conn.execute(
                "INSERT INTO domains(host,first_seen,last_seen) VALUES(?,?,?) "
                "ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen",
                (host, time.time(), time.time()),
            )
        if cursor.rowcount == 0:
            self.duplicate_urls += 1
            self.enqueue_rejections["duplicate_url"] += 1
        else:
            self.queued_this_run[source_group(source)] += 1
            self.queued_hosts.add(host)
        return cursor.rowcount > 0

    def evidence(self, entry: Evidence) -> None:
        if not safe_hostname(entry.hostname):
            return
        with self.conn:
            self.conn.execute(
                "INSERT INTO evidence(host,category,repository,field,origin,payload,last_seen) "
                "VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(host,category,repository,field,origin) "
                "DO UPDATE SET payload=excluded.payload,last_seen=excluded.last_seen",
                (
                    entry.hostname, entry.category, entry.repository, entry.field,
                    (entry.origin or "")[:500], json.dumps(asdict(entry), ensure_ascii=False),
                    time.time(),
                ),
            )

    def prioritize_homepage(
        self,
        host: str,
        *,
        now: float | None = None,
        newest_evidence_at: float = 0.0,
    ) -> bool:
        """Queue a missing homepage for content-backed human review."""
        if not safe_hostname(host) or host in self._skipped_hosts:
            return False
        if self.conn.execute(
            "SELECT 1 FROM evidence WHERE host=? AND repository='site-homepage' LIMIT 1",
            (host,),
        ).fetchone():
            return False
        url = f"https://{host}/"
        checked = time.time() if now is None else now
        row = cast(
            tuple[str, str, str, float, float] | None,
            self.conn.execute(
                "SELECT status,source,error,last_checked,next_check FROM frontier WHERE url=?",
                (url,),
            ).fetchone(),
        )
        if row is not None:
            status, source, error, last_checked, next_check = row
            if status == "inflight":
                return False
            if status != "pending" and next_check > checked:
                stale_non_topical = (
                    status == "done"
                    and not error
                    and (
                        last_checked <= checked - _STALE_HOMEPAGE_RECHECK_SECONDS
                        or (
                            source != "verification-homepage"
                            and newest_evidence_at > last_checked
                            and last_checked <= checked - _PRIOR_HOMEPAGE_RECHECK_SECONDS
                        )
                    )
                )
                if not stale_non_topical:
                    return False
            with self.conn:
                self.conn.execute(
                    "UPDATE frontier SET status='pending',source='verification-homepage',"
                    "priority=MAX(priority,95),next_check=0,error='' WHERE url=?",
                    (url,),
                )
            return True
        return self.add(url, depth=0, source="verification-homepage", priority=95)

    def prioritize_promising_homepages(
        self, *, limit: int = 128, now: float | None = None,
    ) -> int:
        """Resume missing homepage checks for sites with >=2 pages and distinct titles."""
        if limit <= 0:
            return 0
        existing_homepages = {
            host for (host,) in cast(
                list[tuple[str]],
                self.conn.execute(
                    "SELECT DISTINCT host FROM evidence WHERE repository='site-homepage'"
                ).fetchall(),
            )
        }
        hosts = cast(
            list[tuple[str, int, float]],
            self.conn.execute(
                "SELECT host, COUNT(DISTINCT origin) AS page_count, MAX(last_seen) "
                "FROM evidence WHERE repository='site-internal-page' "
                "AND field='verified-content-page' GROUP BY host "
                "HAVING COUNT(DISTINCT origin)>=2 ORDER BY page_count DESC, host"
            ).fetchall(),
        )
        selected = 0
        for host, _page_count, newest_seen in hosts:
            if host in existing_homepages or host in self._skipped_hosts or not safe_hostname(host):
                continue
            page_rows = cast(
                list[tuple[str, str]],
                self.conn.execute(
                    "SELECT origin, payload FROM evidence "
                    "WHERE host=? AND repository='site-internal-page' "
                    "AND field='verified-content-page'",
                    (host,),
                ).fetchall(),
            )
            page_count, title_count = _canonical_verified_pages(host, page_rows)
            if page_count < 2 or title_count < 2:
                continue
            if self.prioritize_homepage(host, now=now, newest_evidence_at=newest_seen):
                selected += 1
                if selected >= limit:
                    break
        return selected

    def clear_homepage_evidence(self, host: str) -> None:
        """Successful rechecks replace old homepage classifications."""
        with self.conn:
            self.conn.execute(
                "DELETE FROM evidence WHERE host=? AND repository='site-homepage'",
                (host,),
            )

    def clear_page_evidence(self, host: str, url: str) -> None:
        """Do not trust an internal page after a failed or changed recheck."""
        with self.conn:
            self.conn.execute(
                "DELETE FROM evidence WHERE host=? AND repository='site-internal-page' AND origin=?",
                (host, url),
            )

    def is_host_qualified(self, host: str) -> bool:
        """Return True when host already has a topical homepage and >=2 verified pages/titles."""
        has_home = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT 1 FROM evidence WHERE host=? AND repository='site-homepage' LIMIT 1",
                (host,),
            ).fetchone(),
        )
        if has_home is None:
            return False
        rows = cast(
            list[tuple[str, str]],
            self.conn.execute(
                "SELECT origin, payload FROM evidence "
                + "WHERE host=? AND repository='site-internal-page' "
                + "AND field='verified-content-page'",
                (host,),
            ).fetchall(),
        )
        page_count, title_count = _canonical_verified_pages(host, rows)
        return page_count >= 2 and title_count >= 2

    def defer_qualified_host_internal(self, host: str) -> int:
        """Defer pending internal/sitemap pages for an already-qualified host."""
        until = time.time() + 30 * 86400
        with self.conn:
            removed = self.conn.execute(
                "UPDATE frontier SET status='deferred', error='already-qualified', "
                + "next_check=? WHERE host=? AND status='pending' "
                + "AND (source LIKE 'internal:%' OR source LIKE 'sitemap:%')",
                (until, host),
            ).rowcount
        return removed

    def _next_scheduled_row(
        self,
        lane: int,
        now: float,
        *,
        source_class: str | None = None,
        exclude_joined: bool = False,
        exclude_outbound: bool = False,
    ) -> tuple[str, str, int, str, str, float] | None:
        """Seek the next eligible host (or due timestamp) using queue indexes."""
        cursor = cast(
            tuple[str, float],
            self.conn.execute(
                "SELECT last_host,last_due FROM frontier_scheduler_cursor WHERE lane=?",
                (lane,),
            ).fetchone(),
        )
        if lane != 3 and not cursor[0] and source_class is None:
            extra_filter = (
                (
                    " AND f.source!='joined-candidate' AND f.source NOT LIKE 'redirect:joined:%'"
                    if exclude_joined
                    else ""
                )
                + (
                    " AND f.source NOT LIKE 'outbound:%' AND f.source NOT LIKE 'redirect:outbound:%'"
                    if exclude_outbound
                    else ""
                )
            )
            first = cast(
                tuple[str, str, int, str, str, float] | None,
                self.conn.execute(f"""
                    SELECT f.url,f.host,f.depth,f.source,f.kind,0.0
                    FROM frontier AS f
                    WHERE f.status='pending' AND f.schedule_lane=?{extra_filter}
                      AND NOT EXISTS(
                          SELECT 1 FROM exhausted_hosts AS e WHERE e.host=f.host
                      )
                      AND NOT EXISTS(
                          SELECT 1 FROM claimed_batch AS b WHERE b.host=f.host
                      )
                      AND (f.kind='directory' OR NOT EXISTS(
                          SELECT 1 FROM skipped_hosts AS k WHERE k.host=f.host
                      ))
                    ORDER BY f.priority DESC,f.host,f.depth,f.url LIMIT 1
                """, (lane,)).fetchone(),
            )
            if first is not None:
                return first

        base = """
            SELECT f.url,f.host,f.depth,f.source,f.kind,s.ready_at
            FROM frontier_schedule AS s
            JOIN frontier AS f ON f.url=s.url
            WHERE s.lane=?
              AND (s.source_class='verification-homepage' OR NOT EXISTS(
                  SELECT 1 FROM exhausted_hosts AS e WHERE e.host=s.host
              ))
              AND NOT EXISTS(
                  SELECT 1 FROM claimed_batch AS b WHERE b.host=s.host
              )
              AND (f.kind='directory' OR NOT EXISTS(
                  SELECT 1 FROM skipped_hosts AS k WHERE k.host=s.host
              ))
        """
        args_prefix: tuple[object, ...] = (lane,)
        if source_class is not None:
            base += " AND s.source_class=?"
            args_prefix += (source_class,)
        else:
            if exclude_joined:
                base += (
                    " AND f.source!='joined-candidate' AND f.source NOT LIKE 'redirect:joined:%'"
                    if lane == 3
                    else " AND s.source_class!='joined-candidate'"
                )
            if exclude_outbound:
                base += (
                    " AND f.source NOT LIKE 'outbound:%' AND f.source NOT LIKE 'redirect:outbound:%'"
                    if lane == 3
                    else " AND s.source_class!='outbound'"
                )
        for after in (True, False):
            if lane == 3:
                suffix = " AND s.ready_at<=?"
                args: tuple[object, ...] = args_prefix + (now,)
                if after:
                    suffix += " AND (s.ready_at,s.host)>(?,?)"
                    args += (cursor[1], cursor[0])
                suffix += " ORDER BY s.ready_at,s.host LIMIT 1"
            else:
                suffix = " AND s.host>?" if after else ""
                args = args_prefix + (cursor[0],) if after else args_prefix
                suffix += " ORDER BY s.host LIMIT 1"
            row = cast(
                tuple[str, str, int, str, str, float] | None,
                self.conn.execute(base + suffix, args).fetchone(),
            )
            if row is not None:
                return row
        return None

    def _next_topical_incomplete_row(
        self,
        *,
        exclude_joined: bool = False,
        exclude_outbound: bool = False,
    ) -> tuple[str, str, int, str, str, float] | None:
        """Prioritize lane-1 internal/sitemap pages for topical homepages with <2 verified pages."""
        cursor = cast(
            tuple[str, float],
            self.conn.execute(
                "SELECT last_host,last_due FROM frontier_scheduler_cursor WHERE lane=1",
            ).fetchone(),
        )
        filters = ""
        if exclude_joined:
            filters += " AND s.source_class!='joined-candidate'"
        if exclude_outbound:
            filters += " AND s.source_class!='outbound'"
        query = f"""
            SELECT f.url,f.host,f.depth,f.source,f.kind,s.ready_at,
                (
                    SELECT COUNT(DISTINCT ev2.origin)
                    FROM evidence AS ev2
                    WHERE ev2.host=s.host
                      AND ev2.repository='site-internal-page'
                      AND ev2.field='verified-content-page'
                ) AS verified_count
            FROM frontier_schedule AS s
            JOIN frontier AS f ON f.url=s.url
            WHERE s.lane=1
              AND (f.source LIKE 'internal:%' OR f.source LIKE 'sitemap:%')
              AND EXISTS(
                  SELECT 1 FROM evidence AS ev
                  WHERE ev.host=s.host AND ev.repository='site-homepage'
              )
              AND NOT EXISTS(
                  SELECT 1 FROM exhausted_hosts AS e WHERE e.host=s.host
              )
              AND NOT EXISTS(
                  SELECT 1 FROM claimed_batch AS b WHERE b.host=s.host
              )
              AND NOT EXISTS(
                  SELECT 1 FROM skipped_hosts AS k WHERE k.host=s.host
              ){filters}
            ORDER BY
                CASE WHEN verified_count=0 THEN 0 ELSE 1 END,
                CASE WHEN s.host>? THEN 0 ELSE 1 END,
                f.priority DESC,
                s.host
        """
        cur = self.conn.execute(query, (cursor[0],))
        try:
            for row in cast(list[tuple[str, str, int, str, str, float, int]], cur.fetchall()):
                url, host, depth, source, kind, due, verified_count = row
                if verified_count >= 2 and self.is_host_qualified(host):
                    continue
                return (url, host, depth, source, kind, due)
        finally:
            cur.close()
        return None

    def claim(
        self,
        limit: int,
        max_pages_domain: int,
        *,
        active_hosts: Collection[str] = (),
    ) -> list[CrawlPage]:
        """Rotate four stages and host cursors without ranking the whole backlog."""
        if limit <= 0 or max_pages_domain <= 0:
            return []
        now = time.time()
        state = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='frontier_scheduler_turn'"
            ).fetchone(),
        )
        turn = (state[0] if state else 0) % 4
        chosen: list[CrawlPage] = []
        source_state = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='frontier_source_turn'"
            ).fetchone(),
        )
        source_turn = (source_state[0] if source_state else 0) % len(_DISCOVERY_SOURCE_CLASSES)
        with self.conn:
            self.conn.execute("DELETE FROM claimed_batch")
            if active_hosts:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO claimed_batch(host) VALUES(?)",
                    [(host,) for host in active_hosts],
                )
            for _ in range(limit):
                joined_allowed = (
                    self.max_joined_attempts is None
                    or self.joined_attempts_this_run < self.max_joined_attempts
                )
                outbound_allowed = (
                    self.max_outbound_attempts is None
                    or self.outbound_attempts_this_run < self.max_outbound_attempts
                )
                for offset in range(4):
                    lane = (turn + offset) % 4
                    if lane == 0:
                        host_cursor = cast(
                            tuple[str] | None,
                            self.conn.execute(
                                "SELECT last_host FROM frontier_scheduler_cursor WHERE lane=0"
                            ).fetchone(),
                        )
                        candidate = self._next_scheduled_row(
                            lane, now, source_class="verification-homepage"
                        )
                        if candidate is None and host_cursor is not None and not host_cursor[0]:
                            candidate = self._next_scheduled_row(
                                lane,
                                now,
                                exclude_joined=True,
                                exclude_outbound=not outbound_allowed,
                            )
                        if candidate is None:
                            for source_offset in range(len(_DISCOVERY_SOURCE_CLASSES)):
                                group = _DISCOVERY_SOURCE_CLASSES[
                                    (source_turn + source_offset)
                                    % len(_DISCOVERY_SOURCE_CLASSES)
                                ]
                                if group == "outbound" and not outbound_allowed:
                                    continue
                                candidate = self._next_scheduled_row(
                                    lane, now, source_class=group
                                )
                                if candidate is not None:
                                    break
                        if candidate is None and joined_allowed:
                            candidate = self._next_scheduled_row(
                                lane, now, source_class="joined-candidate"
                            )
                    elif lane == 1:
                        candidate = self._next_topical_incomplete_row(
                            exclude_joined=not joined_allowed,
                            exclude_outbound=not outbound_allowed,
                        )
                        if candidate is None:
                            candidate = self._next_scheduled_row(
                                lane,
                                now,
                                exclude_joined=not joined_allowed,
                                exclude_outbound=not outbound_allowed,
                            )
                    else:
                        candidate = self._next_scheduled_row(
                            lane,
                            now,
                            exclude_joined=not joined_allowed,
                            exclude_outbound=not outbound_allowed,
                        )
                    if candidate is not None:
                        break
                else:
                    break
                url, host, depth, source, kind, due = candidate
                chosen.append(CrawlPage(url, depth, source, kind))
                if source == "joined-candidate" or source.startswith("redirect:joined:"):
                    self.joined_attempts_this_run += 1
                elif source.startswith("outbound:") or source.startswith("redirect:outbound:"):
                    self.outbound_attempts_this_run += 1
                self.conn.execute(
                    "INSERT OR IGNORE INTO claimed_batch(host) VALUES(?)", (host,)
                )
                self._claimed_per_host[host] += 1
                if self._claimed_per_host[host] >= max_pages_domain:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO exhausted_hosts(host) VALUES(?)", (host,)
                    )
                self.conn.execute(
                    "UPDATE frontier SET status='inflight' WHERE url=?", (url,)
                )
                self.conn.execute(
                    "UPDATE frontier_scheduler_cursor SET last_host=?,last_due=? "
                    "WHERE lane=?",
                    (host, due, lane),
                )
                if lane == 0:
                    source_class = _scheduler_source_class(source)
                    if source_class in _DISCOVERY_SOURCE_CLASSES:
                        source_turn = (
                            _DISCOVERY_SOURCE_CLASSES.index(source_class) + 1
                        ) % len(_DISCOVERY_SOURCE_CLASSES)
                turn = (lane + 1) % 4
            self.conn.execute(
                "INSERT INTO run_state(key,value) VALUES('frontier_scheduler_turn',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (turn,),
            )
            self.conn.execute(
                "INSERT INTO run_state(key,value) VALUES('frontier_source_turn',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (source_turn,),
            )
        return chosen

    def complete(self, page: CrawlPage, error: str = "") -> None:
        if error == "budget-exhausted":
            with self.conn:
                self.conn.execute(
                    "UPDATE frontier SET status='pending',error='' WHERE url=?",
                    (page.url,),
                )
            return
        now = time.time()
        row = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT attempts FROM frontier WHERE url=?", (page.url,)
            ).fetchone(),
        )
        attempts = row[0] if row else 0
        delay = _retry_delay_seconds(error, attempts)
        with self.conn:
            self.conn.execute(
                "UPDATE frontier SET status=?,error=?,last_checked=?,"
                "next_check=?,attempts=attempts+1 WHERE url=?",
                ("failed" if error else "done", error[:240], now, now + delay, page.url),
            )
            if not error:
                self.conn.execute(
                    "UPDATE domains SET last_verified=? WHERE host=?",
                    (now, urlsplit(page.url).hostname or ""),
                )

    def records(self) -> list[Evidence]:
        rows = cast(
            list[tuple[str]],
            self.conn.execute(
                "SELECT payload FROM evidence WHERE last_seen >= ? ORDER BY host,category",
                (time.time() - 180 * 86400,),
            ).fetchall(),
        )
        result: list[Evidence] = []
        for (payload,) in rows:
            data = cast(dict[str, object], json.loads(payload))
            langs = data.get("languages")
            result.append(Evidence(
                hostname=cast(str, data["hostname"]),
                name=cast(str | None, data["name"]),
                category=cast(str, data["category"]),
                languages=tuple(cast(list[str], langs)) if isinstance(langs, list) else (),
                repository=cast(str, data["repository"]),
                extension_id=None,
                family="web-lead",
                field=cast(str, data["field"]),
                origin=cast(str | None, data.get("origin")),
            ))
        return result

    def set_joined_fingerprint(self, fingerprint: str) -> None:
        previous = cast(
            tuple[str] | None,
            self.conn.execute(
                "SELECT digest FROM input_fingerprints WHERE key='joined'"
            ).fetchone(),
        )
        if previous is None or previous[0] != fingerprint:
            with self.conn:
                self.set_joined_cursor(0)
                self.conn.execute(
                    "INSERT INTO input_fingerprints(key,digest) VALUES('joined',?) "
                    "ON CONFLICT(key) DO UPDATE SET digest=excluded.digest",
                    (fingerprint,),
                )

    def joined_cursor(self) -> int:
        row = cast(
            tuple[int] | None,
            self.conn.execute(
                "SELECT value FROM run_state WHERE key='joined_cursor'"
            ).fetchone(),
        )
        return row[0] if row else 0

    def set_joined_cursor(self, value: int) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO run_state(key,value) VALUES('joined_cursor',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (value,),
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
        with self.conn:
            self.conn.execute(
                "INSERT INTO run_state(key,value) VALUES('search_cursor',?) "
                "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
                (count,),
            )

    def seen_hosts(self) -> set[str]:
        return {
            row[0] for row in cast(
                list[tuple[str]],
                self.conn.execute("SELECT DISTINCT host FROM frontier").fetchall(),
            )
        }

    def statistics(self) -> dict[str, object]:
        statuses = dict(cast(
            list[tuple[str, int]],
            self.conn.execute("SELECT status,COUNT(*) FROM frontier GROUP BY status").fetchall(),
        ))
        hosts = cast(int, self.conn.execute("SELECT COUNT(DISTINCT host) FROM frontier").fetchone()[0])
        leads = cast(int, self.conn.execute("SELECT COUNT(DISTINCT host) FROM evidence").fetchone()[0])
        sources = dict(cast(
            list[tuple[str, int]],
            self.conn.execute(
                "SELECT source,COUNT(*) FROM frontier GROUP BY source ORDER BY COUNT(*) DESC LIMIT 25"
            ).fetchall(),
        ))
        categories = dict(cast(
            list[tuple[str, int]],
            self.conn.execute(
                "SELECT category,COUNT(DISTINCT host) FROM evidence GROUP BY category"
            ).fetchall(),
        ))
        return {
            "urls_discovered": sum(statuses.values()),
            "urls_crawled": statuses.get("done", 0),
            "urls_failed": statuses.get("failed", 0),
            "urls_pending": statuses.get("pending", 0),
            "unique_domains": hosts,
            "evidence_domains": leads,
            "statuses": statuses,
            "sources": sources,
            "categories": categories,
            "duplicate_urls": self.duplicate_urls,
        }
