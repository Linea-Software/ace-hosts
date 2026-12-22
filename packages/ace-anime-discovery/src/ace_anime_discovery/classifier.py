"""Candidate classification, eligibility evaluation and discovery reporting."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from ace_anime_discovery import utils
from ace_anime_discovery.anime_diagnostics import summarize_candidates
from ace_anime_discovery.anime_run_report import finalize_run_report, render_run_report_markdown
from ace_anime_discovery.taxonomy import (
    CONTENT_TYPES,
    Evidence,
    content_page_path,
    safe_hostname,
)

MIN_JOINED_DOMAINS = 25_000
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


def load_hostnames(path: Path | None) -> set[str]:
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
    joined = load_hostnames(joined_file)
    pro = load_hostnames(pro_file)
    if len(joined) < MIN_JOINED_DOMAINS or len(pro) < 100:
        raise ValueError("joined or Pro inputs unexpectedly small")
    allowed = load_hostnames(approved_file)
    excluded = load_hostnames(whitelist_file) | load_hostnames(exceptions_file)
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
            report_path = Path(run_report)
            finalize_run_report(
                report_path,
                run_id=current_id if isinstance(current_id, str) else None,
                summary=summary, report=report, rows=ledger,
                decisions=decisions, run_sources=run_sources,
                status="manual_review_required" if growth_guard_triggered else "complete",
            )
            markdown_report = render_run_report_markdown(report_path)
            utils.atomic_write_lines(
                report_path.with_suffix(".md"),
                markdown_report.splitlines(),
            )
    if growth_guard_triggered:
        raise ValueError("anomalous discovery growth: manual review required")
    return summary
