"""Thread-safe robots.txt cache with safe same-host redirects and pacing."""
from __future__ import annotations

import http.client
import re
import socket
import ssl
import threading
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from ace_discovery_core.domain import safe_hostname
from ace_discovery_core.net import AGENT, MAX_ROBOTS, PageResponse, normalize_url
from ace_discovery_core.policy import public_crawl_url

MISSING_ROBOTS_TITLE = re.compile(
    r"\b(?:404|410)\b|(?:page|file|resource)\s+not\s+found|"
    + r"not\s+found|does\s+not\s+exist",
    re.IGNORECASE,
)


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
    """Per-run robots.txt cache respecting Crawl-delay, Request-rate and redirects."""

    def __init__(
        self,
        *,
        default_delay: float = 0.6,
        max_seconds: float = 600.0,
        agent: str = AGENT,
        on_delay: Callable[[str, float], None] | None = None,
    ) -> None:
        self._default_delay: float = default_delay
        self._max_seconds: float = max_seconds
        self._agent: str = agent
        self._on_delay: Callable[[str, float], None] | None = on_delay
        self._lock: threading.Lock = threading.Lock()
        self._guards: dict[str, threading.Lock] = {}
        self._parsers: dict[str, RobotFileParser | None] = {}
        self.missing: set[str] = set()
        self.failures: dict[str, str] = {}
        self.redirects: dict[str, str] = {}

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
                if not self._fetch_robots(host, request_fn):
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
                return False
            if response.status == 429:
                self.failures[host] = "robots-rate-limited"
                return False
            if response.status >= 500:
                self.failures[host] = "robots-temporary-error"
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
            elif response.status == 200:
                if "html" in response.content_type.lower() or b"<html" in response_start:
                    self.failures[host] = "robots-invalid-content"
                    return False
                parser = RobotFileParser()
                parser.parse(response.body.decode("utf-8", "replace").splitlines())
                delay = parser.crawl_delay(self._agent)
                rate = parser.request_rate(self._agent)
                paced = self._default_delay
                if delay is not None:
                    paced = max(paced, float(delay))
                if rate is not None:
                    if rate.requests <= 0:
                        self.failures[host] = "robots-access-denied"
                        return False
                    paced = max(paced, rate.seconds / rate.requests)
                if paced > self._max_seconds:
                    self.failures[host] = "robots-pacing-exceeds-budget"
                    return False
                if self._on_delay is not None:
                    self._on_delay(host, paced)
            else:
                self.failures[host] = f"robots-http-{response.status}"
                return False
            self._parsers[host] = parser
            return True
        except (OSError, ValueError, RuntimeError, http.client.HTTPException, ssl.SSLError) as error:
            reason = (
                "robots-tls-error" if isinstance(error, ssl.SSLError)
                else "robots-dns-error" if isinstance(error, socket.gaierror)
                else "robots-unavailable"
            )
            self.failures[host] = reason
            return False
