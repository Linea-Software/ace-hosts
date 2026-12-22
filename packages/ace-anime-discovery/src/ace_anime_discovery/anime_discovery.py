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
from ace_anime_discovery.anime_diagnostics import summarize_candidates
from ace_anime_discovery.anime_run_report import finalize_run_report
from ace_anime_discovery.catalogs import (
    ADAPTERS,
    CATALOGS,
    MAX_CANDIDATES,
    WEB_QUERIES,
    Catalog,
    parse_catalog,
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
MIN_JOINED_DOMAINS = 25_000
MAX_SITEMAP_URLS = 400
MIN_INDEPENDENT_FAMILIES = 2

# Stable, ordered review-path and check identifiers. Do not change meanings.
ELIGIBILITY_PATH_REQUIREMENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("independent-catalogs", ("policy_allowed", "two_independent_catalog_families")),
    ("catalog-joined-homepage", ("policy_allowed", "independent_catalog_family",
                                 "joined_list_match", "topical_homepage")),
    ("catalog-verified-content", ("policy_allowed", "independent_catalog_family",
                                  "topical_homepage", "two_verified_content_pages",
                                  "two_distinct_content_titles")),
    # Human review only: an independently catalogued reader with multiple
    # verified pages should not require a potentially unavailable homepage.
    ("catalog-verified-pages", ("policy_allowed", "independent_catalog_family",
                                 "two_verified_content_pages",
                                 "two_distinct_content_titles")),
    ("web-original", ("policy_allowed", "no_catalog_family", "web_discovery_lead",
                      "topical_homepage", "two_verified_content_pages",
                      "two_distinct_content_titles")),
)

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


def _eligibility_paths(checks: dict[str, bool]) -> tuple[str, list[dict[str, object]]]:
    """Evaluate all review paths and retain each required check and gap."""
    selected = "none"
    paths: list[dict[str, object]] = []
    for path_code, required in ELIGIBILITY_PATH_REQUIREMENTS:
        gaps = [check for check in required if not checks[check]]
        qualified = not gaps
        if qualified and selected == "none":
            selected = path_code
        paths.append({
            "path_code": path_code,
            "qualified": qualified,
            "required_checks": [
                {"check_code": check, "required": True, "passed": checks[check]}
                for check in required
            ],
            "path_gaps": gaps,
        })
    return selected, paths


def classify(
    records: list[Evidence],
    joined: set[str],
    pro: set[str],
    allowed: set[str],
    excluded: set[str],
) -> tuple[list[dict[str, object]], set[str]]:
    """Separate discovery confidence from approval for public release."""
    group: dict[str, list[Evidence]] = defaultdict(list)
    for record in records:
        group[record.hostname].append(record)
    ledger: list[dict[str, object]] = []
    approved: set[str] = set()
    for host, evidence in sorted(group.items()):
        families = {
            record.family for record in evidence
            if record.family not in {"derived", "web-lead"}
        }
        site_checks = {
            record.field for record in evidence
            if record.repository == "site-homepage"
            and record.field in {"html-title-description", "html-rendered"}
            and record.category in CONTENT_TYPES
        }
        web_leads = {
            record.repository for record in evidence
            if record.repository in {
                "web-link", "web-directory", "brave-search",
                "site-outbound", "joined-candidate",
            }
        }
        website_observed = bool(site_checks and web_leads)
        verified_pages: dict[str, set[str]] = {}
        for record in evidence:
            if (record.repository != "site-internal-page"
                    or record.origin is None or record.field not in {
                        "html-title-description", "html-rendered",
                        "structured-content-page", "verified-content-page",
                    }):
                continue
            url = urlsplit(record.origin)
            if (url.scheme != "https" or url.hostname != host
                    or url.path == "/" or not (
                        record.field == "verified-content-page"
                        or content_page_path(url.path)
                    )):
                continue
            canonical = f"https://{host}{url.path}"
            page_titles = verified_pages.setdefault(canonical, set())
            if record.name and len(record.name.strip()) >= 8:
                page_titles.add(record.name.strip().casefold())
        onsite_pages = sorted(verified_pages)
        onsite_titles = {min(titles) for titles in verified_pages.values() if titles}
        rejected = host in excluded or not safe_hostname(host)
        checks = {
            "policy_allowed": not rejected,
            "two_independent_catalog_families": len(families) >= MIN_INDEPENDENT_FAMILIES,
            "independent_catalog_family": bool(families),
            "joined_list_match": host in joined,
            "topical_homepage": bool(site_checks),
            "two_verified_content_pages": len(onsite_pages) >= 2,
            "two_distinct_content_titles": len(onsite_titles) >= 2,
            "no_catalog_family": not families,
            "web_discovery_lead": bool(web_leads),
        }
        eligibility_path, eligibility_paths = _eligibility_paths(checks)
        qualified_paths = {
            str(path["path_code"]) for path in eligibility_paths
            if path["qualified"] is True
        }
        catalog_verified = "catalog-verified-content" in qualified_paths
        catalog_pages = "catalog-verified-pages" in qualified_paths
        web_original = "web-original" in qualified_paths
        confirmed = len(families) >= MIN_INDEPENDENT_FAMILIES
        catalog_and_site = bool(families and site_checks and host in joined)
        trusted = host in pro or host in allowed or confirmed
        status = (
            "excluded" if rejected else "pro" if host in pro else
            "validated-candidate" if trusted else
            "website-verified" if web_original else "review"
        )
        if trusted and not rejected:
            approved.add(host)
        ledger.append({
            "hostname": host,
            "names": sorted({v.name for v in evidence if v.name}),
            "categories": sorted({
                v.category for v in evidence
                if v.category in CONTENT_TYPES
                and (v.family not in {"derived", "web-lead"}
                     or v.repository == "site-homepage")
            }),
            "languages": sorted({language for v in evidence for language in v.languages}),
            "repositories": sorted({v.repository for v in evidence}),
            "discovery_sources": sorted({v.origin for v in evidence if v.origin})[:15],
            "verification_method": (
                "independent-catalogs" if confirmed else
                "catalog-and-verified-pages" if catalog_verified or catalog_pages else
                "multi-page-website" if web_original else
                "website-observed" if website_observed else
                "unverified-lead"
            ),
            "onsite_content_pages": len(onsite_pages),
            "onsite_distinct_titles": len(onsite_titles),
            "onsite_content_urls": onsite_pages[:8],
            "release_approved": not rejected and (host in pro or host in allowed),
            "decision_reason": (
                "excluded by maintainer policy or infrastructure rule" if rejected
                else "present in curated Pro" if host in pro
                else "merged maintainer-approved seed" if host in allowed
                else "corroborated by independent catalog families" if confirmed
                else "catalog, homepage and distinct verified content pages" if catalog_verified
                else "catalog and distinct verified pages; homepage still requires review" if catalog_pages
                else "homepage and two fetched, distinct content pages" if web_original
                else "homepage topic alone cannot verify a site" if website_observed
                else "insufficient content verification"
            ),
            "review_eligible": eligibility_path != "none",
            "eligibility_path": eligibility_path,
            "eligibility_paths": eligibility_paths,
            "extension_ids": sorted({f"{v.repository}:{v.extension_id}" for v in evidence if v.extension_id}),
            "evidence": sorted({f"{v.repository}:{v.field}" for v in evidence}),
            "licenses": sorted({v.license for v in evidence if v.license is not None}),
            "independent_families": len(families),
            "joined": host in joined,
            "confidence": (
                0 if rejected else 100 if host in pro else
                95 if host in allowed else
                90 if len(families) >= 2 and host in joined else
                80 if len(families) >= 2 else
                85 if catalog_verified else
                75 if catalog_pages else
                75 if web_original else
                60 if catalog_and_site else
                35 if website_observed else 30
            ),
            "status": status,
        })
    for host in sorted(allowed - group.keys()):
        rejected = host in excluded or not safe_hostname(host)
        if not rejected:
            approved.add(host)
        ledger.append({
            "hostname": host, "names": [], "categories": [], "languages": [],
            "repositories": ["maintainer-reviewed"], "discovery_sources": [],
            "verification_method": "maintainer-reviewed", "review_eligible": False,
            "release_approved": not rejected,
            "eligibility_path": "none", "eligibility_paths": [],
            "decision_reason": (
                "excluded by maintainer policy or infrastructure rule"
                if rejected else "merged maintainer-approved seed"
            ),
            "extension_ids": [],
            "evidence": ["seeds/anime-manga.txt"], "licenses": [],
            "independent_families": 0, "joined": host in joined,
            "confidence": 0 if rejected else 95,
            "status": "excluded" if rejected else "validated-candidate",
        })
    ledger.sort(key=lambda entry: str(entry["hostname"]))
    return ledger, approved


def _load_hostnames(path: Path | None) -> set[str]:
    return set(utils.iter_domains(path)) if path and path.is_file() else set()


def build_discovery(
    records: list[Evidence],
    *,
    joined_file: Path,
    pro_file: Path,
    approved_file: Path,
    whitelist_file: Path,
    exceptions_file: Path,
    output_dir: Path,
    checked_at: str,
    crawl_stats: dict[str, object] | None = None,
) -> dict[str, int]:
    if not joined_file.is_file() or not pro_file.is_file():
        raise ValueError("current joined download and Pro list are required")
    joined = _load_hostnames(joined_file)
    pro = _load_hostnames(pro_file)
    if len(joined) < MIN_JOINED_DOMAINS or len(pro) < 100:
        raise ValueError("joined or Pro inputs unexpectedly small")
    allowed = _load_hostnames(approved_file)
    excluded = _load_hostnames(whitelist_file) | _load_hostnames(exceptions_file)
    ledger, eligible = classify(records, joined, pro, allowed, excluded)
    raw_sources = crawl_stats.get("run_host_sources") if crawl_stats is not None else None
    run_sources = cast(dict[str, list[str]], raw_sources) if isinstance(raw_sources, dict) else None
    diagnostics, decisions = summarize_candidates(
        ledger, run_host_sources=run_sources,
        already_in_pro=pro, already_approved=allowed,
    )
    diagnostics_by_host = {cast(str, row["hostname"]): row for row in decisions}
    for row in ledger:
        match = diagnostics_by_host.get(cast(str, row["hostname"]))
        if match is not None:
            row["diagnostics"] = {
                key: value for key, value in match.items()
                if key not in {"hostname", "status", "review_eligible"}
            }
    counts = {
        state: sum(entry["status"] == state for entry in ledger)
        for state in ("pro", "validated-candidate", "website-verified", "review", "excluded")
    }
    counts["website_observed_only"] = sum(
        entry["verification_method"] == "website-observed"
        and entry["independent_families"] == 0 for entry in ledger
    )
    additional = eligible - pro
    growth_guard_triggered = len(additional) > max(3000, len(pro) // 2)
    output_dir.mkdir(parents=True, exist_ok=True)
    utils.atomic_write_lines(
        output_dir / "candidates.jsonl",
        (json.dumps({"detected_at": checked_at, **row}, ensure_ascii=False, sort_keys=True)
         for row in ledger),
    )
    utils.atomic_write_lines(output_dir / "eligible-anime.txt", sorted(eligible))
    summary = {
        "catalog_candidates": len(ledger),
        "candidate_domains": len(ledger),
        "joined_input": len(joined),
        "joined_not_promoted": len(joined - pro - eligible),
        "pro_input": len(pro),
        "new_eligible": len(additional),
        **counts,
    }
    summary["review_candidates"] = sum(
        row["review_eligible"] is True and row["hostname"] not in pro | allowed
        for row in ledger
    )
    utils.atomic_write_lines(output_dir / "summary.json", [json.dumps(summary, sort_keys=True)])
    if crawl_stats is not None:
        report = dict(crawl_stats)
        report.pop("run_host_sources", None)
        report.pop("run_report_path", None)
        report["schema_version"] = 2
        report["counter_scopes"] = {
            "current_run": "Only inspected or queued during this invocation",
            "lifetime_state": "Cumulative counts from the persistent SQLite frontier",
            "candidate_snapshot": "All existing evidence and catalog results at report generation",
        }
        report["lifetime_state"] = {
            key: report[key] for key in (
                "urls_discovered", "urls_crawled", "urls_failed",
                "urls_pending", "unique_domains", "evidence_domains",
            ) if key in report
        }
        report["diagnostics"] = diagnostics
        report["validation"] = {
            "status": "manual_review_required" if growth_guard_triggered else "passed",
            "reason": "anomalous_discovery_growth" if growth_guard_triggered else None,
        }
        report.update({
            "new_domains_not_in_pro": sum(
                row["hostname"] not in pro and row["hostname"] not in allowed for row in ledger
            ),
            "manual_review_candidates": summary["review_candidates"],
            "excluded_domains": counts["excluded"],
            "duplicate_domain_mentions": len(records) - len({item.hostname for item in records}),
            "candidate_categories": dict(sorted(
                (category, sum(category in cast(list[str], row["categories"]) for row in ledger))
                for category in CONTENT_TYPES
            )),
        })
        run_report = crawl_stats.get("run_report_path")
        current_run = crawl_stats.get("current_run")
        current_id = (
            cast(dict[str, object], current_run).get("run_id")
            if isinstance(current_run, dict) else None
        )
        if isinstance(run_report, str):
            finalize_run_report(
                Path(run_report),
                run_id=current_id if isinstance(current_id, str) else None,
                summary=summary, report=report, rows=ledger,
                decisions=decisions, run_sources=run_sources,
                status="manual_review_required" if growth_guard_triggered else "complete",
            )
    if growth_guard_triggered:
        raise ValueError("anomalous discovery growth: manual review required")
    return summary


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
