"""Reusable continuous-pool category crawler and review-proposal helpers."""
from __future__ import annotations

import http.client
import json
import logging
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote, unquote, urljoin, urlsplit

from ace_discovery_core.domain import (
    atomic_write_lines,
    iter_domains,
    normalize_hostname,
    safe_hostname,
)
from ace_discovery_core.frontier import CategoryFrontier, FrontierItem
from ace_discovery_core.html_helpers import (
    is_non_content_internal_url,
    parse_html,
    rank_profile_links,
)
from ace_discovery_core.net import (
    MAX_HTML,
    PageResponse,
    PinnedHttpClient,
    RequestBudget,
    normalize_url,
)
from ace_discovery_core.policy import public_crawl_url
from ace_discovery_core.profile import CandidateRecord, CategoryProfile, VerificationResult
from ace_discovery_core.robots import RobotsCache, RobotsCacheEntry

logger = logging.getLogger("ace-hosts.discovery-core")


@dataclass(frozen=True)
class RunnerConfig:
    state_path: Path
    max_requests: int = 400
    max_seconds: int = 600
    max_depth: int = 2
    max_pages_domain: int = 4
    concurrency: int = 8
    delay: float = 0.5
    timeout: float = 6.0


@dataclass(frozen=True)
class _Inspected:
    item: FrontierItem
    title: str
    verification: VerificationResult | None
    links: tuple[str, ...]
    error: str = ""
    redirect_target: str | None = None
    sitemap_paths: tuple[str, ...] = ()


def parse_brave_web_results(payload: object) -> list[tuple[str, str]]:
    """Read documented Brave JSON web.results safely; ignore non-HTTPS URLs."""
    if not isinstance(payload, dict):
        raise ValueError("invalid search response")
    web = cast(dict[str, object], payload).get("web")
    results = cast(dict[str, object], web).get("results") if isinstance(web, dict) else None
    if not isinstance(results, list):
        raise ValueError("missing web.results")
    parsed: list[tuple[str, str]] = []
    for entry in cast(list[object], results[:30]):
        if not isinstance(entry, dict):
            continue
        item = cast(dict[str, object], entry)
        url = item.get("url")
        title = item.get("title")
        if isinstance(url, str) and url.startswith("https://"):
            parsed.append((url, title[:200] if isinstance(title, str) else ""))
    return parsed


def _redirect_source_and_priority(parent_source: str, parent_host: str) -> tuple[str, int]:
    """Keep redirect priority bounded by its parent lead source."""
    if parent_source.startswith(("outbound:", "redirect:outbound:")):
        return f"redirect:outbound:{parent_host}", 40
    if parent_source == "seed" or parent_source.startswith("redirect:seed:"):
        return f"redirect:seed:{parent_host}", 55
    if parent_source.startswith(("internal:", "redirect:internal:")):
        return f"redirect:internal:{parent_host}", 60
    if parent_source == "public-index" or parent_source.startswith("redirect:public-index:"):
        return f"redirect:public-index:{parent_host}", 60
    return f"redirect:{parent_host}", 35


class CategoryCrawler:
    """Runs any CategoryProfile on top of the shared pinned-DNS engine."""

    def __init__(
        self,
        profile: CategoryProfile,
        config: RunnerConfig,
        *,
        fetch: Callable[..., PageResponse] | None = None,
        skip_hosts: Collection[str] = (),
    ) -> None:
        self.profile: CategoryProfile = profile
        self.config: RunnerConfig = config
        self.frontier: CategoryFrontier = CategoryFrontier(config.state_path, category=profile.category)
        self.frontier.register_skip_hosts(skip_hosts)
        self.budget: RequestBudget = RequestBudget(config.max_requests, config.max_seconds)
        if fetch is None:
            client = PinnedHttpClient()
            self._http_client: PinnedHttpClient | None = client
            self.fetch: Callable[..., PageResponse] = client.get
        else:
            self._http_client = None
            self.fetch = fetch
        self._host_lock: threading.Lock = threading.Lock()
        self._last_host: dict[str, float] = {}
        self._host_delay: dict[str, float] = {}
        self._robots_pending_lock: threading.Lock = threading.Lock()
        self._robots_pending: list[RobotsCacheEntry] = []
        self.robots: RobotsCache = RobotsCache(
            default_delay=config.delay,
            max_seconds=config.max_seconds,
            on_delay=self._set_host_delay,
            initial_entries=self.frontier.load_robots_cache(),
            store_entry=self._queue_robots_entry,
        )
        self.outcomes: Counter[str] = Counter()
        self._verified_homepages: set[str] = set()
        self._attempted_hosts: set[str] = set()
        self._homepage_checked_hosts: set[str] = set()
        self._content_checked_hosts: set[str] = set()
        self._content_verified_hosts: set[str] = set()
        self._sitemap_links_queued: int = 0
        self._search_leads_queued: int = 0
        self.started: float = time.monotonic()

    def _set_host_delay(self, host: str, delay: float) -> None:
        with self._host_lock:
            self._host_delay[host] = delay

    def _queue_robots_entry(self, entry: RobotsCacheEntry) -> None:
        with self._robots_pending_lock:
            self._robots_pending.append(entry)

    def _flush_robots_cache(self) -> None:
        with self._robots_pending_lock:
            if not self._robots_pending:
                return
            batch = self._robots_pending
            self._robots_pending = []
        self.frontier.save_robots_cache(batch)

    def close(self) -> None:
        self._flush_robots_cache()
        if self._http_client is not None:
            self._http_client.close()
        self.frontier.close()

    def seed(
        self,
        *,
        hosts: Iterable[str] = (),
        directories: tuple[str, ...] = (),
        with_public_indexes: bool = True,
    ) -> None:
        for url in ((self.profile.public_indexes if with_public_indexes else ()) + directories):
            self.frontier.add(url, depth=0, source="public-index", kind="directory", priority=100)
        for raw_host in hosts:
            host = normalize_hostname(raw_host)
            if host and safe_hostname(host) and not self.frontier.is_skipped(host):
                self.frontier.add(f"https://{host}/", depth=0, source="seed", priority=60)

    def _request(
        self,
        url: str,
        *,
        max_bytes: int = MAX_HTML,
        headers: dict[str, str] | None = None,
        truncate: bool = False,
    ) -> PageResponse:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        is_robots = parsed.path == "/robots.txt"
        timeout = min(self.config.timeout, 4.0) if is_robots else self.config.timeout
        with self._host_lock:
            now = time.monotonic()
            due = self._last_host.get(host, 0.0)
            pause = max(0.0, due - now)
            self._last_host[host] = max(due, now) + self._host_delay.get(host, self.config.delay)
        if pause:
            time.sleep(pause)
        if headers is not None:
            return self.fetch(
                url, self.budget, timeout=timeout, max_bytes=max_bytes,
                headers=headers, truncate=truncate,
            )
        return self.fetch(url, self.budget, timeout=timeout, max_bytes=max_bytes, truncate=truncate)

    def search(self, token: str | None, *, max_queries: int = 0) -> int:
        """Optionally gather discovery leads from Brave Search API (never auto-published)."""
        if not token or max_queries <= 0 or not self.profile.search_queries:
            return 0
        if not 1 <= max_queries <= 100:
            raise ValueError("max_queries must be between 1 and 100")
        items = list(self.profile.search_queries.items())
        start = self.frontier.search_cursor()
        queued = 0
        for offset in range(max_queries):
            if not self.budget.remaining():
                break
            lang, query = items[(start + offset) % len(items)]
            self.frontier.advance_search_cursor(1)
            url = (
                "https://api.search.brave.com/res/v1/web/search?q="
                + quote(query, safe="")
                + "&count=20"
            )
            try:
                response = self._request(
                    url,
                    max_bytes=250_000,
                    headers={"X-Subscription-Token": token, "Accept": "application/json"},
                    truncate=False,
                )
                if response.status != 200:
                    self.outcomes[f"search-http-{response.status}"] += 1
                    if response.status in (401, 403, 429):
                        break
                    continue
                for address, _title in parse_brave_web_results(cast(object, json.loads(response.body))):
                    host = normalize_hostname(address)
                    if host and safe_hostname(host) and not self.frontier.is_skipped(host):
                        if self.frontier.add(
                            f"https://{host}/",
                            depth=0,
                            source=f"brave-search:{lang}",
                            priority=80,
                        ):
                            queued += 1
            except (OSError, ValueError, RuntimeError, http.client.HTTPException,
                    ssl.SSLError, json.JSONDecodeError) as error:
                self.outcomes[f"search-{type(error).__name__}"] += 1
        self._search_leads_queued += queued
        return queued

    def _inspect(self, item: FrontierItem) -> _Inspected:
        host = item.host
        if not self.robots.allowed(item.url, self._request):
            reason = (
                "sensitive-url" if not public_crawl_url(item.url)
                else "budget-exhausted" if not self.budget.remaining()
                else self.robots.failures.get(host, "robots denied or unavailable")
            )
            return _Inspected(item, "", None, (), reason, self.robots.redirects.get(host))
        try:
            current_url = item.url
            response = self._request(current_url, truncate=True)
            seen = {current_url}
            for _ in range(3):
                if response.status not in (301, 302, 307, 308):
                    break
                target = normalize_url(urljoin(current_url, response.location)) if response.location else None
                if not target or not public_crawl_url(target):
                    return _Inspected(item, "", None, (), "unsafe-redirect")
                target_host = urlsplit(target).hostname
                if target_host != host:
                    if not target_host or not safe_hostname(target_host):
                        return _Inspected(item, "", None, (), "unsafe-redirect")
                    return _Inspected(
                        item, "", None, (), "redirect-other-host", f"https://{target_host}/"
                    )
                if target in seen:
                    return _Inspected(item, "", None, (), "redirect-loop")
                if not self.robots.allowed(target, self._request):
                    return _Inspected(item, "", None, (), "redirect-robots-denied")
                seen.add(target)
                current_url = target
                response = self._request(current_url, truncate=True)
            if response.status in (301, 302, 307, 308):
                return _Inspected(item, "", None, (), "redirect-limit")
            if response.status in (401, 403, 429):
                return _Inspected(item, "", None, (), "access denied")
            if response.status != 200:
                return _Inspected(item, "", None, (), f"http-{response.status}")
            if "html" not in response.content_type.lower():
                return _Inspected(item, "", None, (), "not HTML")
            parsed = parse_html(response.body.decode("utf-8", "replace"))
            is_homepage = item.url == f"https://{host}/"
            verification: VerificationResult | None = None
            if item.kind != "directory":
                if is_homepage:
                    verification = self.profile.verifier.verify_homepage(parsed, current_url)
                else:
                    hp_ok = host in self._verified_homepages or self.frontier.homepage_verified(host)
                    verification = self.profile.verifier.verify_content_page(
                        parsed, current_url, homepage_verified=hp_ok
                    )
            links = rank_profile_links(
                parsed,
                current_url,
                is_topical_text=self.profile.topical_pattern,
                is_content_path=self.profile.content_path_pattern,
                allow_generic_external=item.kind == "directory",
            )
            title = verification.title if verification and verification.title else parsed.title
            sitemap_paths: list[str] = []
            if (
                is_homepage
                and item.kind != "directory"
                and verification is not None
                and verification.verified
                and item.depth < self.config.max_depth
            ):
                sitemap_url = f"https://{host}/sitemap.xml"
                if self.robots.allowed(sitemap_url, self._request) and self.budget.remaining():
                    try:
                        sitemap_resp = self._request(sitemap_url, max_bytes=MAX_HTML, truncate=False)
                        if sitemap_resp.status == 200 and "xml" in sitemap_resp.content_type.lower():
                            root = ET.fromstring(sitemap_resp.body)
                            if root.tag.rsplit("}", 1)[-1] == "urlset":
                                for element in root.iter():
                                    if len(sitemap_paths) >= 8:
                                        break
                                    if element.tag.rsplit("}", 1)[-1] == "loc" and element.text:
                                        loc = normalize_url(element.text)
                                        if not loc or not public_crawl_url(loc):
                                            continue
                                        loc_parts = urlsplit(loc)
                                        if loc_parts.hostname != host or is_non_content_internal_url(loc):
                                            continue
                                        loc_path = unquote(loc_parts.path)
                                        if (
                                            self.profile.topical_pattern.search(loc_path)
                                            or self.profile.content_path_pattern.search(loc_parts.path)
                                        ):
                                            sitemap_paths.append(loc)
                    except (OSError, ValueError, RuntimeError, ET.ParseError, http.client.HTTPException):
                        pass
            return _Inspected(item, title, verification, links, sitemap_paths=tuple(sitemap_paths))
        except (OSError, ValueError, RuntimeError, http.client.HTTPException, ssl.SSLError) as error:
            reason = "budget-exhausted" if not self.budget.remaining() else type(error).__name__
            return _Inspected(item, "", None, (), reason)

    def _record(self, data: _Inspected) -> None:
        self._flush_robots_cache()
        item = data.item
        host = item.host
        self._attempted_hosts.add(host)
        if data.error:
            if data.redirect_target and item.depth < self.config.max_depth:
                redirect_source, redirect_priority = _redirect_source_and_priority(item.source, host)
                self.frontier.add(
                    data.redirect_target,
                    depth=item.depth + 1,
                    source=redirect_source,
                    priority=redirect_priority,
                )
            if data.error != "budget-exhausted":
                self.frontier.clear_evidence(host, item.url)
            self.outcomes[data.error] += 1
            self.frontier.complete(item, data.error)
            return
        is_homepage = item.url == f"https://{host}/"
        verification = data.verification
        if item.kind != "directory" and verification is not None:
            if is_homepage:
                self._homepage_checked_hosts.add(host)
            else:
                self._content_checked_hosts.add(host)
            if verification.verified:
                kind = "homepage" if is_homepage else "content"
                if is_homepage:
                    self._verified_homepages.add(host)
                else:
                    self._content_verified_hosts.add(host)
                self.frontier.record_evidence(
                    host=host,
                    url=item.url,
                    kind=kind,
                    title=verification.title or data.title,
                    reason=verification.reason,
                    signals=verification.positive_signals,
                )
                self.outcomes[f"{kind}_verified"] += 1
            else:
                self.frontier.clear_evidence(host, item.url)
                if is_homepage:
                    self._verified_homepages.discard(host)
                self.outcomes["unverified"] += 1
        else:
            self.outcomes["directory_checked"] += 1
        if item.depth < self.config.max_depth and (
            item.kind == "directory" or (verification is not None and verification.verified)
        ):
            for url in data.sitemap_paths:
                if self.frontier.add(url, depth=item.depth + 1, source=f"sitemap:{host}", priority=45):
                    self._sitemap_links_queued += 1
            for url in data.links:
                target_host = urlsplit(url).hostname
                if not target_host:
                    continue
                if target_host == host:
                    self.frontier.add(url, depth=item.depth + 1, source=f"internal:{host}", priority=75)
                else:
                    self.frontier.add(
                        f"https://{target_host}/",
                        depth=item.depth + 1,
                        source=f"outbound:{host}",
                        priority=50,
                    )
        self.frontier.complete(item)

    def run(self) -> tuple[list[CandidateRecord], dict[str, object]]:
        with ThreadPoolExecutor(max_workers=self.config.concurrency) as workers:
            pending: dict[Future[_Inspected], str] = {}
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
                        pending[workers.submit(self._inspect, item)] = item.host
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.pop(future)
                    self._record(future.result())
                    if self.budget.remaining():
                        exhausted = False
        self._flush_robots_cache()
        candidates = self.frontier.candidates()
        duration = round(time.monotonic() - self.started, 2)
        rps = round(self.budget.requests / duration, 2) if duration > 0 else 0.0
        stats: dict[str, object] = {
            "category": self.profile.category,
            "requests": self.budget.requests,
            "duration_seconds": duration,
            "requests_per_second": rps,
            "funnel": {
                "attempted_hosts": len(self._attempted_hosts),
                "homepage_checked_hosts": len(self._homepage_checked_hosts),
                "homepage_verified_hosts": len(self._verified_homepages),
                "content_checked_hosts": len(self._content_checked_hosts),
                "content_verified_hosts": len(self._content_verified_hosts),
                "sitemap_links_queued": self._sitemap_links_queued,
                "search_leads_queued": self._search_leads_queued,
            },
            "outcomes": dict(sorted(self.outcomes.items())),
            "candidates": len(candidates),
            "review_eligible": sum(item.review_eligible for item in candidates),
        }
        return candidates, stats


def propose_category_seeds(
    candidates: Iterable[CandidateRecord],
    *,
    seed_file: Path,
    excluded_files: Iterable[Path] = (),
    pr_body_path: Path | None = None,
    category: str,
) -> list[str]:
    """Append newly review-eligible hosts into a category seed file for PR review."""
    existing: set[str] = set(iter_domains(seed_file)) if seed_file.is_file() else set()
    excluded: set[str] = set()
    for path in excluded_files:
        if path.is_file():
            excluded.update(iter_domains(path))
    proposed = sorted({
        record.hostname
        for record in candidates
        if record.review_eligible
        and safe_hostname(record.hostname)
        and record.hostname not in existing
        and record.hostname not in excluded
    })
    if proposed:
        atomic_write_lines(seed_file, sorted(existing | set(proposed)))
    if pr_body_path is not None:
        lines = [
            f"## {category} discovery review",
            "",
            f"New review-eligible hosts proposed: **{len(proposed)}**",
            "",
            "Human review is required before merging.",
        ]
        atomic_write_lines(pr_body_path, lines)
    return proposed
