"""Evidence-led anime/manga discovery and bounded public-site scraping.

Catalogs provide candidate homepages; opted-in HTML scraping inspects public
site metadata and outbound leads, subject to robots.txt. Neither a scraped
page nor an unverified web link is an independent catalog confirmation.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ace_anime_discovery import utils
from ace_anime_discovery.anime_browser import BrowserRenderer
from ace_anime_discovery.anime_crawler import CrawlConfig, crawl_web, fingerprint_file
from ace_anime_discovery.catalogs import (
    ADAPTERS,
    CATALOGS,
    MAX_CANDIDATES,
    WEB_QUERIES,
    Catalog,
    parse_catalog,
)
from ace_anime_discovery.classifier import (
    ELIGIBILITY_PATH_REQUIREMENTS,
    MIN_INDEPENDENT_FAMILIES,
    MIN_JOINED_DOMAINS,
    build_discovery,
    classify,
    load_hostnames as _load_hostnames,
)
from ace_anime_discovery.html_extract import (
    MAX_DIRECTORY_LINKS,
    MAX_HTML_BYTES,
    DirectoryLinks,
    SitePage,
)
from ace_anime_discovery.http_client import is_public_dns
from ace_anime_discovery.taxonomy import (
    CATEGORY_PATTERNS,
    CONTENT_PAGE_PATH,
    CONTENT_TYPES,
    SHARED_SUFFIXES,
    SUPPORTED_LANGUAGES,
    Evidence,
    content_page_path,
    is_shared,
    normalize_hostname,
    normalize_languages,
    safe_hostname,
    site_categories,
)

__all__ = [
    "ADAPTERS",
    "CATALOGS",
    "CATEGORY_PATTERNS",
    "CONTENT_PAGE_PATH",
    "CONTENT_TYPES",
    "Catalog",
    "DirectoryLinks",
    "DiscoveryArgs",
    "ELIGIBILITY_PATH_REQUIREMENTS",
    "Evidence",
    "MAX_CANDIDATES",
    "MAX_DIRECTORY_LINKS",
    "MAX_HTML_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_SITEMAP_URLS",
    "MIN_INDEPENDENT_FAMILIES",
    "MIN_JOINED_DOMAINS",
    "PageRenderer",
    "SHARED_SUFFIXES",
    "SUPPORTED_LANGUAGES",
    "SitePage",
    "WEB_QUERIES",
    "build_discovery",
    "classify",
    "content_page_path",
    "fetch_catalog",
    "fetch_directory",
    "fetch_search_leads",
    "fetch_sitemap_evidence",
    "is_shared",
    "main",
    "normalize_hostname",
    "parse_catalog",
    "safe_hostname",
    "scrape_catalog_sites",
    "scrape_site",
    "site_categories",
]

logger = logging.getLogger("ace-hosts.anime-discovery")
MAX_RESPONSE_BYTES = 10_000_000
MAX_SITEMAP_URLS = 400

# Compatibility aliases preserved for internal callers and tests.
_languages = normalize_languages
_public_dns_host = is_public_dns


def _fetch(
    session: requests.Session,
    url: str,
    *,
    timeout: float,
    attempts: int = 3,
    max_bytes: int = MAX_RESPONSE_BYTES,
    content_type: str | None = None,
) -> bytes:
    """Bound downloaded bytes, retries and timeouts; do not follow redirects to HTTP."""
    if not url.startswith("https://"):
        raise ValueError("only HTTPS is permitted")
    for attempt in range(attempts):
        try:
            with session.get(url, timeout=timeout, stream=True, allow_redirects=False) as response:
                response.raise_for_status()
                if 300 <= response.status_code < 400:
                    raise ValueError("redirects are not allowed in discovery")
                if content_type is not None and content_type not in response.headers.get(
                    "Content-Type", ""
                ).lower():
                    raise ValueError("unexpected content type for scraped page")
                size = 0
                body = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("response exceeds discovery byte limit")
                    body.extend(chunk)
                return bytes(body)
        except (requests.RequestException, ValueError):
            if attempt == attempts - 1:
                raise
            time.sleep((1, 2, 4)[min(attempt, 2)])
    raise AssertionError("unreachable")


def fetch_catalog(
    session: requests.Session,
    catalog: Catalog,
    cache_dir: Path,
    *,
    timeout: float = 12,
    refresh: bool = False,
) -> list[Evidence]:
    """Bounded local cache; a failed refresh never silently reuses stale content."""
    path = cache_dir / f"{catalog.name}.json"
    if path.is_file() and not refresh:
        raw = path.read_bytes()
    else:
        raw = _fetch(session, catalog.url, timeout=timeout)
    payload = cast(object, json.loads(raw))
    records = parse_catalog(payload, catalog)
    if not records:
        raise ValueError(f"{catalog.name}: no declared site URLs found")
    if refresh or not path.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        utils.atomic_write_lines(path, [raw.decode("utf-8")])
    return records


def fetch_directory(
    session: requests.Session, url: str, *, timeout: float = 12,
) -> list[Evidence]:
    """Opt-in single-page fetch obeying robots; search hits are weak leads only."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ValueError("directory must have a public HTTPS URL")
    host = normalize_hostname(url)
    if host is None or is_shared(host):
        raise ValueError("directory must use a dedicated public hostname")
    robots = RobotFileParser()
    robots.set_url(f"https://{parsed.netloc}/robots.txt")
    robots.parse(_fetch(
        session, f"https://{parsed.netloc}/robots.txt", timeout=timeout,
    ).decode("utf-8", errors="replace").splitlines())
    if not robots.can_fetch("ace-hosts/0.1", url):
        raise ValueError("directory robots policy disallows discovery")
    page = _fetch(session, url, timeout=timeout)
    parser = DirectoryLinks()
    parser.feed(page.decode("utf-8", errors="replace"))
    records: list[Evidence] = []
    for href in parser.links:
        candidate = normalize_hostname(urljoin(url, href))
        if candidate and candidate != host and safe_hostname(candidate):
            records.append(Evidence(
                candidate, None, "manga", (), "web-directory", None, "web-lead", "href",
            ))
    return records


def fetch_sitemap_evidence(
    session: requests.Session,
    host: str,
    robots: RobotFileParser | None,
    *,
    timeout: float = 6,
) -> list[Evidence]:
    """Read at most one same-origin public sitemap; never recurse into sitemap indexes."""
    sitemap = f"https://{host}/sitemap.xml"
    if robots is not None and not robots.can_fetch("ace-hosts/0.1", sitemap):
        return []
    try:
        raw = _fetch(
            session, sitemap, timeout=timeout, attempts=1,
            max_bytes=MAX_HTML_BYTES, content_type="xml",
        )
        root = ET.fromstring(raw)
    except (OSError, ValueError, requests.RequestException, ET.ParseError):
        return []
    if root.tag.rsplit("}", 1)[-1] != "urlset":
        return []
    matching_paths: set[str] = set()
    categories: set[str] = set()
    for elem in root.iter():
        if len(matching_paths) >= MAX_SITEMAP_URLS:
            break
        if elem.tag.rsplit("}", 1)[-1] != "loc" or not elem.text:
            continue
        try:
            url = urlsplit(elem.text.strip())
            if url.scheme != "https" or url.hostname != host or url.port not in (None, 443):
                continue
        except ValueError:
            continue
        thematic = site_categories(unquote(url.path))
        if not thematic:
            continue
        matching_paths.add(url.path)
        categories.update(thematic)
    if len(matching_paths) < 2:
        return []
    return [
        Evidence(host, None, category, (), "site-sitemap", None, "web-lead", "sitemap-paths")
        for category in sorted(categories or {"manga"})
    ]


class PageRenderer(Protocol):
    def render(self, host: str, *, timeout: float = 6) -> str | None: ...


def scrape_site(
    session: requests.Session,
    host: str,
    joined: set[str],
    *,
    timeout: float = 6,
    browser: PageRenderer | None = None,
    scrape_sitemap: bool = True,
) -> list[Evidence]:
    """Inspect a catalog-nominated site; no bypass of robots or access controls."""
    if not safe_hostname(host) or not _public_dns_host(host):
        return []
    homepage = f"https://{host}/"
    robots: RobotFileParser | None = None
    try:
        robots_data = _fetch(
            session, f"https://{host}/robots.txt",
            timeout=timeout, attempts=1, max_bytes=MAX_HTML_BYTES,
        )
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code != 404:
            raise
    else:
        robots = RobotFileParser()
        robots.parse(robots_data.decode("utf-8", errors="replace").splitlines())
        if not robots.can_fetch("ace-hosts/0.1", homepage):
            logger.info("robots.txt denies homepage scraping: %s", host)
            return []

    html = ""
    try:
        html = _fetch(
            session, homepage, timeout=timeout, attempts=1,
            max_bytes=MAX_HTML_BYTES, content_type="text/html",
        ).decode("utf-8", errors="replace")
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code in (401, 403, 429):
            return []
        if browser is None:
            raise
    except (requests.RequestException, ValueError):
        if browser is None:
            raise

    page = SitePage()
    page.feed(html)
    categories = site_categories(page.topic_text)
    rendered_used = False
    if not categories and browser is not None:
        rendered = browser.render(host, timeout=timeout)
        if rendered:
            page = SitePage()
            page.feed(rendered)
            categories = site_categories(page.topic_text)
            rendered_used = bool(categories)
    results = [
        Evidence(
            host, page.title or None, category, _languages(page.language),
            "site-homepage", None, "web-lead",
            "html-rendered" if rendered_used else "html-title-description",
        )
        for category in categories
    ]
    if scrape_sitemap:
        results.extend(fetch_sitemap_evidence(session, host, robots, timeout=timeout))
    if not results:
        return []
    for href in page.links:
        candidate = normalize_hostname(urljoin(homepage, href))
        if candidate and candidate != host and candidate in joined and safe_hostname(candidate):
            results.append(Evidence(
                candidate, None, "manga", (), "site-outbound", None, "web-lead", "href",
            ))
    return results


def scrape_catalog_sites(
    session: requests.Session,
    records: list[Evidence],
    joined: set[str],
    pro: set[str],
    already_approved: set[str],
    *,
    max_sites: int,
    timeout: float = 6,
    browser_fallback: bool = False,
    max_browser_sites: int = 15,
    scrape_sitemaps: bool = True,
) -> list[Evidence]:
    """Select relevant catalog sites; reuse one optional, lazy Chromium process."""
    groups: dict[str, set[str]] = defaultdict(set)
    for record in records:
        if record.family not in {"derived", "web-lead"} and safe_hostname(record.hostname):
            groups[record.hostname].add(record.family)
    sites = [
        host for host, families in groups.items()
        if host not in pro and host not in already_approved
        and (host in joined or len(families) >= 2)
    ]
    sites.sort(key=lambda host: (-len(groups[host]), -int(host in joined), host))
    scraped: list[Evidence] = []
    browser = BrowserRenderer(max_sites=max_browser_sites) if browser_fallback else None
    total = min(len(sites), max_sites)
    try:
        for index, host in enumerate(sites[:max_sites], start=1):
            logger.debug("site scraping: visiting %s (%d/%d)", host, index, total)
            try:
                evidence = scrape_site(
                    session, host, joined, timeout=timeout, browser=browser,
                    scrape_sitemap=scrape_sitemaps,
                )
                scraped.extend(evidence)
                logger.debug(
                    "site scraping: finished %s (%d evidence item(s))",
                    host, len(evidence),
                )
            except (OSError, ValueError, requests.RequestException) as error:
                logger.debug("site %s skipped: %s", host, error)
    finally:
        if browser is not None:
            browser.close()
    logger.info(
        "site scraping: %d homepages, %d browser fallbacks, %d evidence items",
        min(len(sites), max_sites), browser.attempts if browser else 0, len(scraped),
    )
    return scraped


def fetch_search_leads(
    session: requests.Session, queries: dict[str, str], *, timeout: float,
) -> list[Evidence]:
    """Opt-in official Brave Search JSON API; results alone NEVER qualify."""
    token = os.environ.get("ACE_DISCOVERY_BRAVE_API_KEY")
    if not token:
        raise ValueError("ACE_DISCOVERY_BRAVE_API_KEY is required")
    leads: list[Evidence] = []
    for lang, query in sorted(queries.items()):
        if lang not in SUPPORTED_LANGUAGES:
            raise ValueError("unsupported search language/query")
        if len(query) > 180:
            raise ValueError("query too long")
        url = (
            "https://api.search.brave.com/res/v1/web/search?q="
            + quote(query, safe="") + "&count=20"
        )
        request = requests.Request("GET", url, headers={"X-Subscription-Token": token})
        prepared = session.prepare_request(request)
        with requests.Session() as search_session:
            search_session.headers.update({
                "User-Agent": "ace-hosts/0.1", "X-Subscription-Token": token,
            })
            payload = cast(object, json.loads(_fetch(search_session, prepared.url or url, timeout=timeout)))
        if not isinstance(payload, dict):
            raise ValueError("unexpected search API response")
        web = cast(dict[str, object], payload).get("web")
        results = cast(dict[str, object], web).get("results") if isinstance(web, dict) else None
        if not isinstance(results, list):
            raise ValueError("missing search results")
        for raw_result in cast(list[object], results[:20]):
            if not isinstance(raw_result, dict):
                continue
            result = cast(dict[str, object], raw_result)
            host = normalize_hostname(result.get("url"))
            if host and safe_hostname(host):
                name = result.get("title")
                leads.append(Evidence(
                    host, name if isinstance(name, str) else None,
                    "manga", (lang,), "brave-search", None, "web-lead", "url",
                ))
        time.sleep(1)
    return leads


class DiscoveryArgs(argparse.Namespace):
    output_dir: Path = utils.PROJECT_ROOT / "downloads" / "anime-discovery"
    downloads_dir: Path = utils.PROJECT_ROOT / "downloads"
    hosts_dir: Path = utils.PROJECT_ROOT / "hosts"
    cache_dir: Path = utils.PROJECT_ROOT / "downloads" / "anime-discovery-cache"
    refresh: bool = False
    require_core_catalogs: bool = False
    scrape_sites: bool = False
    max_scrape_sites: int = 60
    browser_fallback: bool = False
    max_browser_sites: int = 15
    scrape_sitemaps: bool = True
    directory_url: list[str] | None = None
    brave_search: bool = False
    queries_file: Path | None = None
    crawl_web: bool = False
    crawl_requests: int = 220
    crawl_seconds: int = 600
    crawl_depth: int = 3
    crawl_workers: int = 4
    crawl_pages_per_domain: int = 3
    crawl_seed_hosts: int = 1200
    crawl_joined_hosts: int = 1500
    crawl_joined_attempts: int = 600
    crawl_outbound_attempts: int = 200
    crawl_search_queries: int = 24
    crawl_state: Path = utils.PROJECT_ROOT / "downloads" / "anime-discovery" / "crawl-state.sqlite"
    crawl_query_templates: Path | None = None
    crawl_directory_url: list[str] | None = None
    crawl_public_indexes: bool = True
    approved_file: Path = utils.PROJECT_ROOT / "seeds" / "anime-manga.txt"
    whitelist: Path = utils.PROJECT_ROOT / "whitelist.txt"
    exceptions: Path = utils.PROJECT_ROOT / "exceptions" / "anime-manga.txt"
    timeout: float = 12


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DiscoveryArgs.output_dir)
    parser.add_argument("--downloads-dir", type=Path, default=DiscoveryArgs.downloads_dir)
    parser.add_argument("--hosts-dir", type=Path, default=DiscoveryArgs.hosts_dir)
    parser.add_argument("--cache-dir", type=Path, default=DiscoveryArgs.cache_dir)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument(
        "--require-core-catalogs", action="store_true",
        help="Fail if a core independent reader ecosystem is unavailable",
    )
    parser.add_argument("--brave-search", action="store_true", help="Opt-in official JSON search API")
    parser.add_argument(
        "--scrape-sites", action="store_true",
        help="Scrape public HTML metadata of catalog-nominated anime sites",
    )
    parser.add_argument(
        "--max-scrape-sites", type=int, default=60,
        help="Maximum HTTPS homepages to scrape (1..120, default 60)",
    )
    parser.add_argument(
        "--browser-fallback", action="store_true",
        help="Use bounded headless Chromium if static HTML lacks thematic metadata",
    )
    parser.add_argument(
        "--max-browser-sites", type=int, default=15,
        help="Limit dynamic browser rendering attempts (1..30, default 15)",
    )
    parser.add_argument(
        "--no-sitemaps", dest="scrape_sitemaps", action="store_false",
        help="Do not inspect the same-origin /sitemap.xml",
    )
    parser.add_argument("--queries-file", type=Path, help="JSON map of language to search query")
    parser.add_argument(
        "--crawl-web", action="store_true",
        help="Run independent persistent web discovery and verification",
    )
    parser.add_argument("--crawl-requests", type=int, default=220)
    parser.add_argument("--crawl-seconds", type=int, default=600)
    parser.add_argument("--crawl-depth", type=int, default=3)
    parser.add_argument("--crawl-workers", type=int, default=4)
    parser.add_argument("--crawl-pages-per-domain", type=int, default=3)
    parser.add_argument("--crawl-seed-hosts", type=int, default=1200)
    parser.add_argument(
        "--crawl-joined-hosts", type=int, default=1500,
        help="Unreviewed joined domains sampled per run (0 to disable)",
    )
    parser.add_argument(
        "--crawl-joined-attempts", type=int, default=600,
        help="Maximum joined-candidate hosts attempted per run (0 to disable)",
    )
    parser.add_argument(
        "--crawl-outbound-attempts", type=int, default=200,
        help="Maximum outbound lead hosts attempted per run (0 to disable)",
    )
    parser.add_argument(
        "--crawl-search-queries", type=int, default=24,
        help="Official Brave API calls per run (requires API key)",
    )
    parser.add_argument("--crawl-state", type=Path, default=DiscoveryArgs.crawl_state)
    parser.add_argument("--crawl-directory-url", action="append", default=[])
    parser.add_argument(
        "--crawl-query-templates", type=Path,
        help="JSON language-to-search-template map with {topic} and {terms}",
    )
    parser.add_argument(
        "--no-crawl-public-indexes", dest="crawl_public_indexes", action="store_false",
    )
    parser.add_argument(
        "--directory-url", action="append", default=[],
        help="Opt-in public directory (one HTML page, robots respected)",
    )
    parser.add_argument("--approved-file", type=Path, default=DiscoveryArgs.approved_file)
    parser.add_argument("--whitelist", type=Path, default=DiscoveryArgs.whitelist)
    parser.add_argument("--exceptions", type=Path, default=DiscoveryArgs.exceptions)
    parser.add_argument("--timeout", type=float, default=12)
    args = parser.parse_args(argv, namespace=DiscoveryArgs())
    if not 1 <= args.max_scrape_sites <= 120:
        parser.error("--max-scrape-sites must be between 1 and 120")
    if not 1 <= args.max_browser_sites <= 30:
        parser.error("--max-browser-sites must be between 1 and 30")
    utils.setup_logging()
    records: list[Evidence] = []
    crawl_stats: dict[str, object] | None = None
    succeeded: set[str] = set()
    with requests.Session() as session:
        session.headers.update({"User-Agent": "ace-hosts/0.1 (public catalog discovery)"})
        for catalog in CATALOGS:
            try:
                result = fetch_catalog(
                    session, catalog, args.cache_dir,
                    timeout=args.timeout, refresh=args.refresh,
                )
                records.extend(result)
                succeeded.add(catalog.family)
                logger.info("%s: %d declared site URLs", catalog.name, len(result))
            except (OSError, ValueError, requests.RequestException, json.JSONDecodeError) as error:
                logger.warning("%s unavailable: %s", catalog.name, error)
        if args.brave_search:
            try:
                queries = WEB_QUERIES
                if args.queries_file is not None:
                    custom = cast(object, json.loads(args.queries_file.read_text(encoding="utf-8")))
                    if not isinstance(custom, dict):
                        raise ValueError("query file must be a language-to-query JSON object")
                    queries = cast(dict[str, str], custom)
                records.extend(fetch_search_leads(session, queries, timeout=args.timeout))
            except (OSError, ValueError, requests.RequestException) as error:
                logger.warning("web search disabled after error: %s", error)
        for url in args.directory_url or []:
            try:
                records.extend(fetch_directory(session, url, timeout=args.timeout))
            except (OSError, ValueError, requests.RequestException) as error:
                logger.warning("directory %s skipped: %s", url, error)
        if args.scrape_sites:
            joined = _load_hostnames(args.downloads_dir / "anime-manga" / "newedgex-joined.txt")
            pro = _load_hostnames(args.hosts_dir / "anime-manga.txt")
            approved = _load_hostnames(args.approved_file)
            records.extend(scrape_catalog_sites(
                session, records, joined, pro, approved,
                max_sites=args.max_scrape_sites, timeout=min(args.timeout, 6),
                browser_fallback=args.browser_fallback,
                max_browser_sites=args.max_browser_sites,
                scrape_sitemaps=args.scrape_sitemaps,
            ))
    if args.crawl_web:
        try:
            templates: dict[str, str] | None = None
            if args.crawl_query_templates is not None:
                source = cast(object, json.loads(args.crawl_query_templates.read_text(encoding="utf-8")))
                if not isinstance(source, dict):
                    raise ValueError("crawl query templates must be a JSON object")
                typed_source = cast(dict[object, object], source)
                if not all(isinstance(key, str) and isinstance(value, str)
                           for key, value in typed_source.items()):
                    raise ValueError("crawl query templates must map languages to strings")
                templates = cast(dict[str, str], source)
            joined_path = args.downloads_dir / "anime-manga" / "newedgex-joined.txt"
            web_records, crawl_stats = crawl_web(
                records,
                CrawlConfig(
                    args.crawl_state, max_requests=args.crawl_requests,
                    max_seconds=args.crawl_seconds, max_depth=args.crawl_depth,
                    concurrency=args.crawl_workers,
                    max_pages_domain=args.crawl_pages_per_domain,
                    max_browser=args.max_browser_sites if args.browser_fallback else 0,
                    max_seed_hosts=args.crawl_seed_hosts,
                    max_joined_hosts=args.crawl_joined_hosts,
                    max_joined_attempts=args.crawl_joined_attempts,
                    max_outbound_attempts=args.crawl_outbound_attempts,
                    max_search_queries=args.crawl_search_queries,
                    report_path=args.output_dir / "crawl-report.sqlite",
                ),
                directories=tuple(args.crawl_directory_url or []),
                public_indexes=args.crawl_public_indexes,
                search_token=os.environ.get("ACE_DISCOVERY_BRAVE_API_KEY"),
                search_templates=templates,
                joined_hosts=utils.iter_domains(joined_path) if joined_path.is_file() else (),
                joined_fingerprint=fingerprint_file(joined_path) if joined_path.is_file() else None,
                skip_hosts=(
                    _load_hostnames(args.hosts_dir / "anime-manga.txt")
                    | _load_hostnames(args.approved_file)
                    | _load_hostnames(args.whitelist)
                    | _load_hostnames(args.exceptions)
                ),
            )
            records.extend(web_records)
        except (OSError, ValueError, RuntimeError) as error:
            logger.error("web crawl failed: %s", error)
            return 1
    if args.require_core_catalogs and not {"mangayomi", "aidoku", "miru", "lnreader"} <= succeeded:
        logger.error("at least one core independent catalog is missing; refusing to publish")
        return 1
    if (len(succeeded - {"derived"}) < MIN_INDEPENDENT_FAMILIES
            and not (args.crawl_web and crawl_stats is not None
                     and crawl_stats.get("evidence_domains", 0))):
        logger.error("no sufficient catalog or independent web discovery input")
        return 1
    try:
        summary = build_discovery(
            records, joined_file=args.downloads_dir / "anime-manga" / "newedgex-joined.txt",
            pro_file=args.hosts_dir / "anime-manga.txt",
            approved_file=args.approved_file, whitelist_file=args.whitelist,
            exceptions_file=args.exceptions, output_dir=args.output_dir,
            checked_at=date.today().isoformat(), crawl_stats=crawl_stats,
        )
    except (ValueError, OSError) as error:
        logger.error("discovery failed: %s", error)
        return 1
    logger.info("discovery summary: %s", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
