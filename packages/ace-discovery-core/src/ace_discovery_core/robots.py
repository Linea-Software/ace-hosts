"""Thread-safe robots.txt cache with safe same-host redirects and pacing."""
from __future__ import annotations

import http.client
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from ace_discovery_core.domain import safe_hostname
from ace_discovery_core.net import AGENT, MAX_ROBOTS, PageResponse, normalize_url
from ace_discovery_core.policy import public_crawl_url

ROBOTS_POLICY_TTL_SECONDS = 7 * 86400.0
ROBOTS_TEMP_ERROR_TTL_SECONDS = 86400.0

ROBOTS_CACHE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS robots_cache (
    host TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    failure TEXT NOT NULL DEFAULT '',
    delay REAL NOT NULL DEFAULT 0,
    redirect_target TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS robots_cache_expires ON robots_cache(expires_at);
"""

MISSING_ROBOTS_TITLE = re.compile(
    r"\b(?:404|410)\b|(?:page|file|resource)\s+not\s+found|"
    + r"not\s+found|does\s+not\s+exist",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RobotsCacheEntry:
    """Serializable robots.txt outcome persisted with conservative TTLs."""

    host: str
    status: str
    body: str
    failure: str
    delay: float
    redirect_target: str
    expires_at: float


def missing_robots_html(body: bytes) -> bool:
    """Recognize only an explicit HTML not-found page, never a challenge."""
    sample = body[:8192].decode("utf-8", "replace")
    title = re.search(
        r"<title(?:\s+[^>]*)?>([^<]{1,200})</title\s*>",
        sample,
        re.IGNORECASE,
    )
    return bool(title and MISSING_ROBOTS_TITLE.search(title.group(1)))


class RobotsCache:
    """Thread-safe robots.txt cache with optional persistent load/store hooks."""

    def __init__(
        self,
        *,
        default_delay: float = 0.6,
        max_seconds: float = 600.0,
        agent: str = AGENT,
        on_delay: Callable[[str, float], None] | None = None,
        load_entry: Callable[[str], RobotsCacheEntry | None] | None = None,
        initial_entries: Iterable[RobotsCacheEntry] = (),
        store_entry: Callable[[RobotsCacheEntry], None] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._default_delay: float = default_delay
        self._max_seconds: float = max_seconds
        self._agent: str = agent
        self._on_delay: Callable[[str, float], None] | None = on_delay
        self._load_entry: Callable[[str], RobotsCacheEntry | None] | None = load_entry
        self._store_entry: Callable[[RobotsCacheEntry], None] | None = store_entry
        self._now_fn: Callable[[], float] = now_fn
        self._lock: threading.Lock = threading.Lock()
        self._guards: dict[str, threading.Lock] = {}
        self._parsers: dict[str, RobotFileParser | None] = {}
        self.missing: set[str] = set()
        self.failures: dict[str, str] = {}
        self.redirects: dict[str, str] = {}
        for entry in initial_entries:
            self._apply_cached_entry(entry)

    def _apply_cached_entry(self, entry: RobotsCacheEntry) -> bool:
        if entry.expires_at <= self._now_fn():
            return False
        host = entry.host
        if entry.status == "allow":
            parser = RobotFileParser()
            parser.parse(entry.body.splitlines())
            paced = max(self._default_delay, entry.delay)
            if paced > self._max_seconds:
                self.failures[host] = "robots-pacing-exceeds-budget"
                return True
            if self._on_delay is not None:
                self._on_delay(host, paced)
            self._parsers[host] = parser
            return True
        if entry.status == "missing":
            self.missing.add(host)
            self._parsers[host] = None
            return True
        if entry.status in ("denied", "error") and entry.failure:
            self.failures[host] = entry.failure
            if entry.redirect_target:
                self.redirects[host] = entry.redirect_target
            return True
        return False

    def _persist(
        self,
        host: str,
        *,
        status: str,
        body: str = "",
        failure: str = "",
        delay: float = 0.0,
        redirect_target: str = "",
        ttl: float,
    ) -> None:
        if self._store_entry is None:
            return
        self._store_entry(
            RobotsCacheEntry(
                host=host,
                status=status,
                body=body[:MAX_ROBOTS],
                failure=failure,
                delay=delay,
                redirect_target=redirect_target,
                expires_at=self._now_fn() + ttl,
            )
        )

    def allowed(self, url: str, request_fn: Callable[..., PageResponse]) -> bool:
        if not public_crawl_url(url):
            return False
        host = urlsplit(url).hostname
        if host is None:
            return False
        with self._lock:
            guard = self._guards.setdefault(host, threading.Lock())
        with guard:
            if host in self.failures:
                return False
            if host not in self._parsers:
                loaded = self._load_entry(host) if self._load_entry is not None else None
                if loaded is not None and self._apply_cached_entry(loaded):
                    if host in self.failures:
                        return False
                elif not self._fetch_robots(host, request_fn):
                    return False
            parser = self._parsers[host]
        return parser is None or parser.can_fetch(self._agent, url)

    def _fetch_robots(self, host: str, request_fn: Callable[..., PageResponse]) -> bool:
        robots_url = f"https://{host}/robots.txt"
        try:
            response = request_fn(robots_url, max_bytes=MAX_ROBOTS)
            seen = {robots_url}
            for _ in range(2):
                if response.status not in (301, 302, 303, 307, 308) or not response.location:
                    break
                target = normalize_url(urljoin(robots_url, response.location))
                if not target:
                    break
                target_parts = urlsplit(target)
                target_host = target_parts.hostname
                if target_host != host:
                    candidate = f"https://{target_host}/" if target_host else ""
                    if target_host and safe_hostname(target_host) and public_crawl_url(candidate):
                        self.redirects[host] = candidate
                    break
                robots_path_ok = (
                    target_parts.path.casefold().endswith("/robots.txt")
                    and not target_parts.query
                    and public_crawl_url(
                        f"https://{target_host}{target_parts.path.rsplit('/', 1)[0]}/"
                    )
                )
                if target in seen or not (public_crawl_url(target) or robots_path_ok):
                    break
                seen.add(target)
                robots_url = target
                response = request_fn(robots_url, max_bytes=MAX_ROBOTS)
            if response.status in (401, 403):
                self.failures[host] = "robots-access-denied"
                self._persist(
                    host,
                    status="denied",
                    failure="robots-access-denied",
                    ttl=ROBOTS_POLICY_TTL_SECONDS,
                )
                return False
            if response.status == 429:
                self.failures[host] = "robots-rate-limited"
                self._persist(
                    host,
                    status="error",
                    failure="robots-rate-limited",
                    ttl=ROBOTS_TEMP_ERROR_TTL_SECONDS,
                )
                return False
            if response.status >= 500:
                self.failures[host] = "robots-temporary-error"
                self._persist(
                    host,
                    status="error",
                    failure="robots-temporary-error",
                    ttl=ROBOTS_TEMP_ERROR_TTL_SECONDS,
                )
                return False
            response_start = response.body[:512].lower()
            html_response = (
                "html" in response.content_type.lower()
                or b"<html" in response_start
                or b"<!doctype html" in response_start
            )
            soft_missing = (
                response.status == 200
                and html_response
                and b"user-agent:" not in response.body.lower()
                and missing_robots_html(response.body)
            )
            parser: RobotFileParser | None = None
            if response.status in (404, 410) or soft_missing:
                self.missing.add(host)
                self._persist(host, status="missing", ttl=ROBOTS_POLICY_TTL_SECONDS)
            elif response.status == 200:
                if "html" in response.content_type.lower() or b"<html" in response_start:
                    self.failures[host] = "robots-invalid-content"
                    self._persist(
                        host,
                        status="denied",
                        failure="robots-invalid-content",
                        ttl=ROBOTS_POLICY_TTL_SECONDS,
                    )
                    return False
                raw_text = response.body.decode("utf-8", "replace")
                parser = RobotFileParser()
                parser.parse(raw_text.splitlines())
                delay = parser.crawl_delay(self._agent)
                rate = parser.request_rate(self._agent)
                paced = self._default_delay
                if delay is not None:
                    paced = max(paced, float(delay))
                if rate is not None:
                    if rate.requests <= 0:
                        self.failures[host] = "robots-access-denied"
                        self._persist(
                            host,
                            status="denied",
                            failure="robots-access-denied",
                            ttl=ROBOTS_POLICY_TTL_SECONDS,
                        )
                        return False
                    paced = max(paced, rate.seconds / rate.requests)
                if paced > self._max_seconds:
                    self.failures[host] = "robots-pacing-exceeds-budget"
                    self._persist(
                        host,
                        status="denied",
                        failure="robots-pacing-exceeds-budget",
                        delay=paced,
                        ttl=ROBOTS_POLICY_TTL_SECONDS,
                    )
                    return False
                if self._on_delay is not None:
                    self._on_delay(host, paced)
                self._persist(
                    host,
                    status="allow",
                    body=raw_text,
                    delay=paced,
                    ttl=ROBOTS_POLICY_TTL_SECONDS,
                )
            else:
                reason = f"robots-http-{response.status}"
                self.failures[host] = reason
                self._persist(
                    host,
                    status="error",
                    failure=reason,
                    redirect_target=self.redirects.get(host, ""),
                    ttl=ROBOTS_TEMP_ERROR_TTL_SECONDS,
                )
                return False
            self._parsers[host] = parser
            return True
        except (OSError, ValueError, RuntimeError, http.client.HTTPException, ssl.SSLError) as error:
            if isinstance(error, RuntimeError) and "budget" in str(error).lower():
                return False
            reason = (
                "robots-tls-error" if isinstance(error, ssl.SSLError)
                else "robots-dns-error" if isinstance(error, socket.gaierror)
                else "robots-unavailable"
            )
            self.failures[host] = reason
            self._persist(
                host,
                status="error",
                failure=reason,
                ttl=ROBOTS_TEMP_ERROR_TTL_SECONDS,
            )
            return False
