"""Persistent, bounded, robots-aware public-web discovery frontier.

The SQLite state is an untrusted collection of leads. Only independently
verified, maintainer-approved proposals can reach the release pipeline.
All network traffic is HTTPS to pinned, DNS-validated public addresses;
cross-host redirects become fresh, robots-checked leads; proxies, authentication
and access-control bypass are forbidden.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import socket
import ssl
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from ace_anime_discovery.anime_browser import BrowserRenderer
from ace_anime_discovery.anime_content_verification import (
    ContentVerificationResult,
    verify_content_page,
)
from ace_anime_discovery.anime_crawl_policy import public_crawl_url
from ace_anime_discovery.anime_diagnostics import source_group
from ace_anime_discovery.anime_run_report import RunReport
from ace_anime_discovery.anime_search import parse_brave_results, search_queries
from ace_anime_discovery.frontier import (
    DEFAULT_MAX_JOINED_ATTEMPTS,
    CrawlPage,
    Frontier,
    _DISCOVERY_SOURCE_CLASSES,  # pyright: ignore[reportPrivateUsage]
    _scheduler_source_class,  # pyright: ignore[reportPrivateUsage]
)
from ace_anime_discovery.html_extract import (
    EMPTY_PAGE_TITLE,
    MAX_ANCHORS_PER_PAGE,
    MAX_LINKS_PER_PAGE,
    MISSING_ROBOTS_TITLE,
    OPAQUE_CONTENT_ANCHOR,
    LinkCollector,
    SitePage,
    is_non_content_internal_url,
    missing_robots_html,
    ranked_links,
)
from ace_anime_discovery.http_client import (
    AGENT,
    MAX_HTML,
    MAX_ROBOTS,
    PageResponse,
    PinnedHttpClient,
    RequestBudget,
    normalize_url,
    resolved_public_addresses,
    safe_get,
)
from ace_anime_discovery.taxonomy import (
    Evidence,
    content_page_path,
    has_topical_hostname_hint,
    is_shared,
    normalize_hostname,
    normalize_languages,
    safe_hostname,
    site_categories,
)

__all__ = [
    "AGENT",
    "CrawlConfig",
    "CrawlPage",
    "EMPTY_PAGE_TITLE",
    "Frontier",
    "InspectedPage",
    "LinkCollector",
    "MAX_ANCHORS_PER_PAGE",
    "MAX_HTML",
    "MAX_LINKS_PER_PAGE",
    "MAX_ROBOTS",
    "MISSING_ROBOTS_TITLE",
    "OPAQUE_CONTENT_ANCHOR",
    "PUBLIC_INDEXES",
    "PageResponse",
    "RequestBudget",
    "WebCrawler",
    "_DISCOVERY_SOURCE_CLASSES",
    "_scheduler_source_class",
    "crawl_web",
    "fingerprint_file",
    "is_shared",
    "missing_robots_html",
    "normalize_url",
    "ranked_links",
    "resolved_public_addresses",
    "safe_get",
]

logger = logging.getLogger("ace-hosts.anime-crawler")

# Indexes are only leads, never independent verification. Operators can add
# licensed, permitted directories with --crawl-directory-url.
PUBLIC_INDEXES: tuple[str, ...] = (
    "https://en.wikipedia.org/wiki/Webtoon",
    "https://en.wikipedia.org/wiki/Manga",
    "https://en.wikipedia.org/wiki/Anime",
    "https://github.com/topics/manga-reader",
    "https://github.com/topics/anime-streaming",
)


@dataclass(frozen=True)
class CrawlConfig:
    state_path: Path
    max_requests: int = 220
    max_seconds: int = 600
    max_depth: int = 3
    max_pages_domain: int = 3
    concurrency: int = 4
    delay: float = 0.6
    timeout: float = 6
    max_browser: int = 8
    max_search_queries: int = 24
    max_seed_hosts: int = 1200
    max_joined_hosts: int = 1500
    max_joined_attempts: int = DEFAULT_MAX_JOINED_ATTEMPTS
    report_path: Path | None = None

    def validate(self) -> None:
        if (not 1 <= self.max_requests <= 10_000 or
                not 1 <= self.max_seconds <= 7200 or
                not 0 <= self.max_depth <= 6 or
                not 1 <= self.max_pages_domain <= 20 or
                not 1 <= self.concurrency <= 12 or
                not 0 <= self.delay <= 60 or
                not 1 <= self.timeout <= 30 or
                not 0 <= self.max_browser <= 30 or
                not 0 <= self.max_search_queries <= 300 or
                not 0 <= self.max_seed_hosts <= 10_000 or
                not 0 <= self.max_joined_hosts <= 10_000 or
                not 0 <= self.max_joined_attempts <= 10_000):
            raise ValueError("invalid bounded crawler configuration")


@dataclass(frozen=True)
class InspectedPage:
    page: CrawlPage
    title: str
    categories: tuple[str, ...]
    languages: tuple[str, ...]
    links: tuple[str, ...]
    sitemap_paths: tuple[str, ...]
    error: str = ""
    needs_browser: bool = False
    content_verification: ContentVerificationResult | None = None
    redirect_target: str | None = None


class WebCrawler:
    def __init__(
        self,
        config: CrawlConfig,
        fetch: Callable[..., PageResponse] | None = None,
        *,
        skip_hosts: Collection[str] = (),
    ) -> None:
        config.validate()
        self.config: CrawlConfig = config
        self.frontier: Frontier = Frontier(
            config.state_path, max_joined_attempts=config.max_joined_attempts,
        )
        self.frontier.register_skip_hosts(skip_hosts)
        self.budget: RequestBudget = RequestBudget(config.max_requests, config.max_seconds)
        if fetch is None:
            client = PinnedHttpClient()
            self._http_client: PinnedHttpClient | None = client
            self.fetch: Callable[..., PageResponse] = client.get
        else:
            self._http_client = None
            self.fetch = fetch
        self._robots: dict[str, RobotFileParser | None] = {}
        self._robots_missing: set[str] = set()
        self._robots_failures: dict[str, str] = {}
        self._robots_redirects: dict[str, str] = {}
        self._robots_lock: threading.Lock = threading.Lock()
        self._robots_guards: dict[str, threading.Lock] = {}
        self._last_host: dict[str, float] = {}
        self._host_delay: dict[str, float] = {}
        self._host_lock: threading.Lock = threading.Lock()
        self.retries: int = 0
        self.errors: Counter[str] = Counter()
        self.browser_rendered: int = 0
        self.started: float = time.monotonic()
        self.run_id: str = uuid.uuid4().hex
        self._run_host_sources: dict[str, set[str]] = {}
        self._run_attempted_hosts: set[str] = set()
        self._run_homepage_fetched: set[str] = set()
        self._run_attempted_homepages: set[str] = set()
        self._run_homepage_matched: set[str] = set()
        self._run_content_verified: set[str] = set()
        # Restore previously verified topical homepages so internal content
        # pages fetched in a later run keep their parent genre context.
        self._homepage_categories: dict[str, tuple[str, ...]] = self.frontier.homepage_categories()
        self._run_outcomes: Counter[str] = Counter()
        self._http_lock: threading.Lock = threading.Lock()
        report_path = config.report_path or config.state_path.parent / "crawl-report.sqlite"
        if report_path.resolve() == config.state_path.resolve():
            raise ValueError("run report and crawler state paths must differ")
        self.report: RunReport = RunReport(report_path, self.run_id)
        self._progress_last: float = self.started
        self._processed_pages: int = 0
        self._http_status: Counter[str] = Counter()
        self._http_errors: Counter[str] = Counter()
        self._http_latency: Counter[str] = Counter()

    def close(self) -> None:
        if self._http_client is not None:
            self._http_client.close()
        self.report.close()
        self.frontier.close()

    def seed(
        self,
        records: list[Evidence],
        *,
        directories: tuple[str, ...] = (),
        with_public_indexes: bool = True,
        skip_hosts: Collection[str] = (),
    ) -> None:
        self.frontier.register_skip_hosts(skip_hosts)
        for url in ((PUBLIC_INDEXES if with_public_indexes else ()) + directories):
            self.frontier.add(
                url, depth=0, source="public-index", kind="directory", priority=100,
            )
        families: dict[str, set[str]] = {}
        for entry in records:
            if safe_hostname(entry.hostname) and not self.frontier.is_skipped(entry.hostname):
                families.setdefault(entry.hostname, set()).add(entry.family)
        if self.config.max_seed_hosts == 0:
            return
        seen = self.frontier.seen_hosts()
        candidates = sorted(families, key=lambda host: (
            host in seen,
            -len(families[host] - {"derived", "web-lead"}),
            host,
        ))
        selected = 0
        for host in candidates:
            if host in seen:
                continue
            if self.frontier.add(
                "https://" + host + "/", depth=0, source="catalog",
                priority=45 if len(families[host] - {"derived", "web-lead"}) >= 2 else 35,
            ):
                selected += 1
            if selected >= self.config.max_seed_hosts:
                break

    def seed_joined(
        self,
        hosts: Iterable[str],
        *,
        skip_hosts: Collection[str] = (),
        fingerprint: str | None = None,
    ) -> None:
        """Incrementally inspect untrusted community domains over many runs."""
        if self.config.max_joined_hosts == 0:
            return
        self.frontier.register_skip_hosts(skip_hosts)
        if fingerprint is not None:
            self.frontier.set_joined_fingerprint(fingerprint)
        offset = self.frontier.joined_cursor()
        previously_seen = self.frontier.seen_hosts()
        selected = 0
        consumed = offset
        exhausted = True
        for i, hostname in enumerate(hosts):
            if i < offset:
                continue
            consumed = i + 1
            host = normalize_hostname(hostname)
            if (host and not self.frontier.is_skipped(host)
                    and host not in previously_seen and safe_hostname(host)):
                priority = 20 if has_topical_hostname_hint(host) else 10
                if self.frontier.add(
                    "https://" + host + "/", depth=0,
                    source="joined-candidate", priority=priority,
                ):
                    self.frontier.evidence(Evidence(
                        host, None, "unknown", (), "joined-candidate", None,
                        "web-lead", "domain", origin="newedgex-joined",
                    ))
                    selected += 1
            if selected >= self.config.max_joined_hosts:
                exhausted = False
                break
        self.frontier.set_joined_cursor(0 if exhausted else consumed)
        logger.info("joined backlog: queued %d unverified hosts", selected)

    def _request(
        self,
        url: str,
        *,
        max_bytes: int = MAX_HTML,
        headers: dict[str, str] | None = None,
    ) -> PageResponse:
        """Bounded per-host pacing and one retry for transient server failures."""
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        stage = (
            "robots" if parsed.path == "/robots.txt" else
            "sitemap" if parsed.path == "/sitemap.xml" else
            "search" if host == "api.search.brave.com" else "page"
        )
        request_timeout = min(self.config.timeout, 4.0) if stage == "robots" else self.config.timeout
        for attempt in range(2):
            with self._host_lock:
                now = time.monotonic()
                due = self._last_host.get(host, 0.0)
                pause = max(0.0, due - now)
                self._last_host[host] = max(due, now) + self._host_delay.get(
                    host, self.config.delay
                )
            if pause:
                time.sleep(pause)
            started = time.monotonic()
            try:
                response = self.fetch(
                    url, self.budget, timeout=request_timeout,
                    max_bytes=max_bytes, headers=headers,
                )
            except Exception as error:
                duration = time.monotonic() - started
                with self._http_lock:
                    self._http_errors[stage + ":" + type(error).__name__] += 1
                    self._http_latency[
                        "under_1s" if duration < 1 else
                        "under_5s" if duration < 5 else "over_5s"
                    ] += 1
                self.report.record_http(
                    host, stage, error_code=type(error).__name__,
                    latency_ms=max(0, int(duration * 1000)), attempt=attempt + 1,
                )
                # Do not retry dead-host robots timeouts/connection failures;
                # retrying them doubles worker time wasted on offline domains.
                if (stage != "robots"
                        and isinstance(error, (TimeoutError, ConnectionError))
                        and attempt == 0 and self.budget.remaining()):
                    self.retries += 1
                    time.sleep(0.5)
                    continue
                raise
            duration = time.monotonic() - started
            with self._http_lock:
                self._http_status[stage + ":" + str(response.status)] += 1
                self._http_latency[
                    "under_1s" if duration < 1 else
                    "under_5s" if duration < 5 else "over_5s"
                ] += 1
            self.report.record_http(
                host, stage, status_code=response.status,
                latency_ms=max(0, int(duration * 1000)), attempt=attempt + 1,
            )
            if response.status in {500, 502, 503, 504} and attempt == 0 and self.budget.remaining():
                self.retries += 1
                time.sleep(0.5)
                continue
            # Never retry 401/403/429: an access-control response is final.
            return response
        raise RuntimeError("retry budget exhausted")

    def search(
        self,
        token: str | None,
        templates: dict[str, str] | None = None,
    ) -> None:
        if not token or self.config.max_search_queries == 0:
            return
        for lang, query in search_queries(
            max_queries=self.config.max_search_queries,
            start_index=self.frontier.search_cursor(), templates=templates,
        ):
            if not self.budget.remaining():
                break
            self.frontier.advance_search_cursor(1)
            url = (
                "https://api.search.brave.com/res/v1/web/search?q="
                + quote(query, safe="") + "&count=20"
            )
            try:
                result = self._request(
                    url, max_bytes=250_000,
                    headers={"X-Subscription-Token": token, "Accept": "application/json"},
                )
                if result.status != 200:
                    self.errors[f"search-http-{result.status}"] += 1
                    if result.status in (401, 403, 429):
                        break
                    continue
                for address, title in parse_brave_results(cast(object, json.loads(result.body))):
                    host = normalize_hostname(address)
                    if host and safe_hostname(host) and not self.frontier.is_skipped(host):
                        self.frontier.add(
                            "https://" + host + "/", depth=0,
                            source="brave-search:" + lang, priority=85,
                        )
                        self.frontier.evidence(Evidence(
                            host, title or None, "manga", (lang,),
                            "brave-search", None, "web-lead", "url", origin=address,
                        ))
            except (OSError, ValueError, RuntimeError, http.client.HTTPException,
                    ssl.SSLError, json.JSONDecodeError) as error:
                self.errors[type(error).__name__] += 1

    def _allowed(self, url: str) -> bool:
        if not public_crawl_url(url):
            return False
        host = urlsplit(url).hostname
        if host is None:
            return False
        with self._robots_lock:
            guard = self._robots_guards.setdefault(host, threading.Lock())
        with guard:
            if host in self._robots_failures:
                return False
            if host not in self._robots:
                robots_url = "https://" + host + "/robots.txt"
                try:
                    response = self._request(robots_url, max_bytes=MAX_ROBOTS)
                    seen_robots = {robots_url}
                    for _ in range(2):
                        if response.status not in (301, 302, 303, 307, 308) or not response.location:
                            break
                        target = normalize_url(urljoin(robots_url, response.location))
                        if not target:
                            break
                        target_host = urlsplit(target).hostname
                        if target_host != host:
                            # Cross-host robots redirects remain fail-closed for this
                            # host, while queuing the safe target as a fresh lead.
                            candidate = f"https://{target_host}/" if target_host else ""
                            if (target_host and safe_hostname(target_host)
                                    and public_crawl_url(candidate)):
                                self._robots_redirects[host] = candidate
                            break
                        target_parts = urlsplit(target)
                        robots_path_ok = (
                            target_parts.path.casefold().endswith("/robots.txt")
                            and not target_parts.query
                            and public_crawl_url(
                                f"https://{target_host}{target_parts.path.rsplit('/', 1)[0]}/"
                            )
                        )
                        if target in seen_robots or not (public_crawl_url(target) or robots_path_ok):
                            break
                        seen_robots.add(target)
                        robots_url = target
                        response = self._request(robots_url, max_bytes=MAX_ROBOTS)
                    if response.status in (401, 403):
                        self._robots_failures[host] = "robots-access-denied"
                        return False
                    if response.status == 429:
                        self._robots_failures[host] = "robots-rate-limited"
                        return False
                    if response.status >= 500:
                        self._robots_failures[host] = "robots-temporary-error"
                        return False
                    parser: RobotFileParser | None = None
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
                    if response.status in (404, 410) or soft_missing:
                        self._robots_missing.add(host)
                        logger.debug(
                            "robots absent: host=%s status=%d; public HTML paths only",
                            host, response.status,
                        )
                    elif response.status == 200:
                        if ("html" in response.content_type.lower()
                                or b"<html" in response.body[:512].lower()):
                            self._robots_failures[host] = "robots-invalid-content"
                            return False
                        parser = RobotFileParser()
                        parser.parse(response.body.decode("utf-8", "replace").splitlines())
                        delay = parser.crawl_delay(AGENT)
                        rate = parser.request_rate(AGENT)
                        paced_delay = self.config.delay
                        if delay is not None:
                            paced_delay = max(paced_delay, float(delay))
                        if rate is not None:
                            if rate.requests <= 0:
                                self._robots_failures[host] = "robots-access-denied"
                                return False
                            paced_delay = max(paced_delay, rate.seconds / rate.requests)
                        if paced_delay > self.config.max_seconds:
                            self._robots_failures[host] = "robots-pacing-exceeds-budget"
                            return False
                        with self._host_lock:
                            self._host_delay[host] = paced_delay
                    else:
                        self._robots_failures[host] = f"robots-http-{response.status}"
                        logger.debug("robots denied: host=%s status=%d", host, response.status)
                        return False
                    self._robots[host] = parser
                except (OSError, ValueError, RuntimeError, http.client.HTTPException,
                        ssl.SSLError) as error:
                    reason = (
                        "robots-tls-error" if isinstance(error, ssl.SSLError)
                        else "robots-dns-error" if isinstance(error, socket.gaierror)
                        else "robots-unavailable"
                    )
                    self._robots_failures[host] = reason
                    logger.debug(
                        "robots fetch failed: host=%s cause=%s detail=%s",
                        host, reason, type(error).__name__,
                    )
                    return False
            robots = self._robots[host]
        return robots is None or robots.can_fetch(AGENT, url)

    def _inspect(self, page: CrawlPage) -> InspectedPage:
        parts = urlsplit(page.url)
        host = parts.hostname or ""
        logger.debug(
            "crawl visiting: host=%s path=%s source=%s depth=%d",
            host, parts.path or "/", page.source, page.depth,
        )
        if not self._allowed(page.url):
            reason = (
                "sensitive-url" if not public_crawl_url(page.url)
                else "budget-exhausted" if not self.budget.remaining()
                else self._robots_failures.get(host, "robots denied or unavailable")
            )
            return InspectedPage(
                page, "", (), (), (), (), reason,
                redirect_target=self._robots_redirects.get(host),
            )
        try:
            effective_url = page.url
            response = self._request(effective_url)
            seen_redirects = {effective_url}
            for _ in range(3):
                if response.status not in (301, 302, 307, 308):
                    break
                target = normalize_url(urljoin(effective_url, response.location)) if response.location else None
                if not target or not public_crawl_url(target):
                    return InspectedPage(page, "", (), (), (), (), "unsafe-redirect")
                target_host = urlsplit(target).hostname
                if target_host != host:
                    if not target_host or not safe_hostname(target_host):
                        return InspectedPage(page, "", (), (), (), (), "unsafe-redirect")
                    return InspectedPage(
                        page, "", (), (), (), (), "redirect-other-host",
                        redirect_target=f"https://{target_host}/",
                    )
                if target in seen_redirects:
                    return InspectedPage(page, "", (), (), (), (), "redirect-loop")
                if not self._allowed(target):
                    return InspectedPage(page, "", (), (), (), (), "redirect-robots-denied")
                seen_redirects.add(target)
                effective_url = target
                response = self._request(effective_url)
            if response.status in (301, 302, 307, 308):
                return InspectedPage(page, "", (), (), (), (), "redirect-limit")
            if response.status in (401, 403, 429):
                return InspectedPage(page, "", (), (), (), (), "access denied")
            if response.status != 200:
                return InspectedPage(page, "", (), (), (), (), "http-" + str(response.status))
            if "html" not in response.content_type.lower():
                return InspectedPage(page, "", (), (), (), (), "not HTML")
            text = response.body.decode("utf-8", "replace")
            parser = SitePage()
            parser.feed(text)
            verification = (
                verify_content_page(
                    text, effective_url,
                    homepage_categories=self._homepage_categories.get(host, ()),
                    parsed_soup=parser.soup,
                )
                if page.url != f"https://{host}/" and page.kind != "directory"
                else None
            )
            categories = site_categories(parser.topic_text)
            links = ranked_links(
                text, effective_url, allow_generic_external=page.kind == "directory",
                allow_opaque_internal=bool(categories),
                parsed_soup=parser.soup,
            )
            if page.source == "joined-candidate":
                prominent = site_categories(" ".join((
                    parser.title, parser.og_title, parser.description,
                    parser.keywords, *parser.headings, *parser.json_ld,
                )))
                thematic_internal = sum(
                    urlsplit(link).hostname == host
                    and bool(site_categories(unquote(urlsplit(link).path)))
                    for link in links
                )
                if not prominent and thematic_internal < 2:
                    categories = ()
            paths: list[str] = []
            # Only spend a sitemap request on topical homepages; skip non-content paths.
            if page.depth == 0 and page.kind != "directory" and categories:
                sitemap = "https://" + host + "/sitemap.xml"
                if self._allowed(sitemap) and self.budget.remaining():
                    try:
                        sitemap_data = self._request(sitemap, max_bytes=MAX_HTML)
                        if sitemap_data.status == 200 and "xml" in sitemap_data.content_type.lower():
                            root = ET.fromstring(sitemap_data.body)
                            if root.tag.rsplit("}", 1)[-1] == "urlset":
                                for element in root.iter():
                                    if len(paths) >= 8:
                                        break
                                    if element.tag.rsplit("}", 1)[-1] == "loc" and element.text:
                                        loc = normalize_url(element.text)
                                        if (loc and urlsplit(loc).hostname == host
                                                and not is_non_content_internal_url(loc)
                                                and (site_categories(unquote(urlsplit(loc).path))
                                                     or content_page_path(urlsplit(loc).path))):
                                            paths.append(loc)
                    except (OSError, ValueError, RuntimeError, ET.ParseError, http.client.HTTPException):
                        pass
            return InspectedPage(
                page, parser.title, categories, normalize_languages(parser.language),
                links, tuple(paths),
                needs_browser=not categories and page.depth == 0 and page.kind != "directory",
                content_verification=verification,
            )
        except (OSError, ValueError, RuntimeError, http.client.HTTPException, ssl.SSLError) as error:
            return InspectedPage(
                page, "", (), (), (), (),
                "budget-exhausted" if not self.budget.remaining() else type(error).__name__,
            )

    def _record(self, data: InspectedPage, browser: BrowserRenderer | None) -> None:
        page = data.page
        host = urlsplit(page.url).hostname or ""
        self._run_attempted_hosts.add(host)
        if page.url == f"https://{host}/":
            self._run_attempted_homepages.add(host)
        self._run_host_sources.setdefault(host, set()).add(source_group(page.source))
        page_type = (
            "directory" if page.kind == "directory" else
            "homepage" if page.url == f"https://{host}/" else "content"
        )
        self._processed_pages += 1
        now = time.monotonic()
        if self._processed_pages % 100 == 0 or now - self._progress_last >= 60:
            self._progress_last = now
            logger.info(
                "crawl progress: pages=%d hosts=%d topical=%d requests=%d/%d errors=%d",
                self._processed_pages, len(self._run_attempted_hosts),
                len(self._run_homepage_matched),
                self.budget.requests, self.config.max_requests,
                sum(self.errors.values()),
            )
        if data.error:
            if data.redirect_target and page.depth < self.config.max_depth:
                target = normalize_url(data.redirect_target)
                if target and public_crawl_url(target):
                    target_host = urlsplit(target).hostname
                    if target_host and safe_hostname(target_host) and not self.frontier.is_skipped(target_host):
                        self.frontier.add(
                            target, depth=page.depth + 1,
                            source="redirect:" + host, priority=85,
                        )
                        self.frontier.evidence(Evidence(
                            target_host, None, "unknown", (), "web-link", None,
                            "web-lead", "redirect", origin=page.url,
                        ))
            self._run_outcomes[data.error] += 1
            self.report.record_page(
                host, source_group(page.source), page_type, data.error,
            )
            logger.debug(
                "crawl skipped: host=%s path=%s reason=%s",
                host, urlsplit(page.url).path or "/", data.error,
            )
            if data.error != "budget-exhausted":
                if page.url == "https://" + host + "/":
                    self.frontier.clear_homepage_evidence(host)
                else:
                    self.frontier.clear_page_evidence(host, page.url)
            self.frontier.complete(page, data.error)
            self.errors[data.error] += 1
            return
        if page.url == "https://" + host + "/":
            self.frontier.clear_homepage_evidence(host)
        else:
            self.frontier.clear_page_evidence(host, page.url)
        categories = data.categories
        languages = data.languages
        title = data.title
        method = "html-title-description"
        if data.needs_browser and browser is not None and self.budget.remaining():
            html = browser.render(host, timeout=self.config.timeout)
            if html:
                parser = SitePage()
                parser.feed(html)
                categories = site_categories(parser.topic_text)
                languages = normalize_languages(parser.language) or languages
                title = parser.title or title
                method = "html-rendered"
                self.browser_rendered += 1
        is_homepage = page.url == "https://" + host + "/"
        if is_homepage:
            self._run_homepage_fetched.add(host)
            if categories:
                self._run_homepage_matched.add(host)
                self._homepage_categories[host] = categories
            else:
                self._homepage_categories.pop(host, None)
        verification = data.content_verification
        structured_content = bool(
            not is_homepage and page.kind != "directory"
            and verification is not None and verification.verified
        )
        if structured_content and verification is not None:
            title = verification.title or title
            categories = verification.categories
            method = "verified-content-page"
            self._run_content_verified.add(host)
        elif not is_homepage:
            categories = ()
        outcome = (
            "homepage_topical" if is_homepage and categories else
            "homepage_unverified" if is_homepage else
            "content_verified" if structured_content else "content_checked"
        )
        self._run_outcomes[outcome] += 1

        def signal_codes(values: tuple[str, ...]) -> tuple[str, ...]:
            return tuple("CONTENT_" + code.upper() + "_V1" for code in values)

        self.report.record_page(
            host, source_group(page.source), page_type, outcome,
            reason_codes=signal_codes(verification.codes) if verification else (),
            positive_signals=(
                signal_codes(verification.positive_signals) if verification else
                ("HOMEPAGE_TOPIC_MATCH_V1",) if is_homepage and categories else ()
            ),
            negative_signals=(
                signal_codes(verification.negative_signals) if verification else
                ("HOMEPAGE_NO_TOPIC_V1",) if is_homepage else ()
            ),
        )
        if page.kind != "directory" and safe_hostname(host) and (
                (is_homepage and categories) or structured_content):
            if categories:
                logger.debug(
                    "crawl matched: host=%s categories=%s method=%s",
                    host, ",".join(categories), method,
                )
            repository = "site-homepage" if is_homepage else "site-internal-page"
            for category in categories or ("unknown",):
                self.frontier.evidence(Evidence(
                    host, title or None, category, languages, repository, None,
                    "web-lead", method, origin=page.url,
                ))
        if structured_content and host not in self._run_attempted_homepages:
            self.frontier.prioritize_homepage(host)
        already_qualified = (
            page.kind != "directory"
            and ((is_homepage and bool(categories)) or structured_content)
            and self.frontier.is_host_qualified(host)
        )
        if already_qualified:
            deferred = self.frontier.defer_qualified_host_internal(host)
            if deferred:
                logger.debug("crawl early-stop: deferred %d internal URLs for %s", deferred, host)
        if not already_qualified:
            for loc in data.sitemap_paths:
                self.frontier.add(
                    loc, depth=page.depth + 1, source="sitemap:" + host, priority=25,
                )
        if page.depth >= self.config.max_depth or not (categories or page.kind == "directory"):
            self.frontier.complete(page)
            return
        for url in data.links:
            target = urlsplit(url).hostname
            if target is None:
                continue
            if target == host:
                if not already_qualified:
                    self.frontier.add(
                        url, depth=page.depth + 1, source="internal:" + host, priority=80,
                    )
            elif safe_hostname(target) and not self.frontier.is_skipped(target):
                self.frontier.add(
                    "https://" + target + "/", depth=page.depth + 1,
                    source="outbound:" + host, priority=55,
                )
                self.frontier.evidence(Evidence(
                    target, None, "manga", (), "web-link", None,
                    "web-lead", "href", origin=page.url,
                ))
        self.frontier.complete(page)

    def run(self) -> dict[str, object]:
        browser = BrowserRenderer(max_sites=self.config.max_browser) if self.config.max_browser else None
        completion_queued = self.frontier.prioritize_promising_homepages()
        if completion_queued:
            logger.info("crawl completion: prioritized %d missing homepages", completion_queued)
        logger.info(
            "crawl started: workers=%d request_limit=%d time_limit=%.0fs",
            self.config.concurrency, self.config.max_requests, self.config.max_seconds,
        )
        try:
            with ThreadPoolExecutor(max_workers=self.config.concurrency) as workers:
                pending: dict[Future[InspectedPage], str] = {}
                exhausted = False
                while pending or (not exhausted and self.budget.remaining()):
                    while (
                        not exhausted
                        and self.budget.remaining()
                        and len(pending) < self.config.concurrency
                    ):
                        slots = self.config.concurrency - len(pending)
                        batch = self.frontier.claim(
                            slots,
                            self.config.max_pages_domain,
                            active_hosts=set(pending.values()),
                        )
                        if not batch:
                            exhausted = True
                            break
                        for item in batch:
                            host = urlsplit(item.url).hostname or ""
                            pending[workers.submit(self._inspect, item)] = host
                    if not pending:
                        break
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        pending.pop(future)
                        self._record(future.result(), browser)
                        if self.budget.remaining():
                            exhausted = False
        finally:
            if browser is not None:
                browser.close()
        stats = self.frontier.statistics()
        records = self.frontier.records()
        run_funnel = {
            "queued_hosts": len(self.frontier.queued_hosts),
            "attempted_hosts": len(self._run_attempted_hosts),
            "html_homepage_hosts": len(self._run_homepage_fetched),
            "topical_homepage_hosts": len(self._run_homepage_matched),
            "content_page_hosts_verified": len(self._run_content_verified),
        }
        current_run: dict[str, object] = {
            "run_id": self.run_id,
            "funnel": run_funnel,
            "requests": self.budget.requests,
            "request_budget": self.config.max_requests,
            "duration_seconds": round(time.monotonic() - self.started, 2),
            "http_statuses": dict(sorted(self._http_status.items())),
            "http_errors": dict(sorted(self._http_errors.items())),
            "http_latency_buckets": dict(sorted(self._http_latency.items())),
            "page_outcomes": dict(sorted(self._run_outcomes.items())),
            "queued_urls_by_source": dict(sorted(self.frontier.queued_this_run.items())),
            "enqueue_rejections": dict(sorted(self.frontier.enqueue_rejections.items())),
            "joined_attempts": self.frontier.joined_attempts_this_run,
            "max_joined_attempts": self.config.max_joined_attempts,
            "robots_missing_hosts": len(self._robots_missing),
            "robots_errors": dict(sorted(Counter(self._robots_failures.values()).items())),
        }
        self.report.put_metadata("current_run", current_run)
        self.report.put_metadata("lifetime_state", {
            key: stats[key] for key in (
                "urls_discovered", "urls_crawled", "urls_failed",
                "urls_pending", "unique_domains", "evidence_domains",
            ) if key in stats
        })
        self.report.put_metadata("status", "crawl_complete")
        stats.update({
            "current_run": current_run,
            "run_report_path": str(self.report.path),
            "run_host_sources": {
                host: sorted(groups) for host, groups in sorted(self._run_host_sources.items())
            },
            "requests": self.budget.requests,
            "request_budget": self.config.max_requests,
            "duration_seconds": round(time.monotonic() - self.started, 2),
            "browser_rendered": self.browser_rendered,
            "retry_count": self.retries,
            "robots_missing_hosts": len(self._robots_missing),
            "errors": dict(self.errors),
            "websites_verified": len({e.hostname for e in records if e.repository == "site-homepage"}),
            "language_distribution": dict(Counter(lang for e in records for lang in e.languages)),
        })
        logger.info(
            "crawl finished: pages=%d hosts=%d topical=%d failures=%d "
            + "requests=%d/%d duration=%.1fs",
            self._processed_pages, len(self._run_attempted_hosts),
            len(self._run_homepage_matched), sum(self.errors.values()),
            self.budget.requests, self.config.max_requests,
            time.monotonic() - self.started,
        )
        return stats


def fingerprint_file(path: Path) -> str:
    """Stream a SHA-256 of the current upstream list, without loading it."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def crawl_web(
    records: list[Evidence],
    config: CrawlConfig,
    *,
    directories: tuple[str, ...] = (),
    public_indexes: bool = True,
    search_token: str | None = None,
    search_templates: dict[str, str] | None = None,
    joined_hosts: Iterable[str] = (),
    joined_fingerprint: str | None = None,
    skip_hosts: Collection[str] = (),
) -> tuple[list[Evidence], dict[str, object]]:
    crawler = WebCrawler(config, skip_hosts=skip_hosts)
    try:
        crawler.seed(
            records, directories=directories,
            with_public_indexes=public_indexes, skip_hosts=skip_hosts,
        )
        crawler.seed_joined(
            joined_hosts, skip_hosts=skip_hosts, fingerprint=joined_fingerprint,
        )
        crawler.search(search_token, templates=search_templates)
        stats = crawler.run()
        return crawler.frontier.records(), stats
    finally:
        crawler.close()
