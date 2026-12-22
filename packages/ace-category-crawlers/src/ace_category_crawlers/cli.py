"""Unified CLI for non-anime category discovery crawlers."""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from ace_discovery_core.domain import (
    PROJECT_ROOT,
    atomic_write_lines,
    iter_domains,
    setup_logging,
)
from ace_discovery_core.profile import CategoryProfile
from ace_discovery_core.runner import (
    CategoryCrawler,
    RunnerConfig,
    propose_category_seeds,
)

from ace_category_crawlers.ai_tools import AI_TOOLS_PROFILE
from ace_category_crawlers.gambling import GAMBLING_PROFILE
from ace_category_crawlers.report import render_category_report_markdown, write_category_report
from ace_category_crawlers.streaming import STREAMING_PROFILE

PROFILES: dict[str, CategoryProfile] = {
    STREAMING_PROFILE.category: STREAMING_PROFILE,
    AI_TOOLS_PROFILE.category: AI_TOOLS_PROFILE,
    GAMBLING_PROFILE.category: GAMBLING_PROFILE,
}

logger = logging.getLogger("ace-hosts.category-discovery")


class CliArgs(argparse.Namespace):
    category: str | None = None
    list_categories: bool = False
    output_dir: Path | None = None
    hosts_dir: Path = PROJECT_ROOT / "hosts"
    seeds_dir: Path = PROJECT_ROOT / "seeds"
    exceptions_dir: Path = PROJECT_ROOT / "exceptions"
    whitelist: Path = PROJECT_ROOT / "whitelist.txt"
    directory_url: list[str] | None = None
    seed_file: Path | None = None
    no_public_indexes: bool = False
    requests: int = 400
    seconds: int = 600
    depth: int = 2
    workers: int = 8
    pages_per_domain: int = 4
    propose: bool = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a category discovery crawler.")
    parser.add_argument("--category", choices=sorted(PROFILES))
    parser.add_argument("--list-categories", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--hosts-dir", type=Path, default=CliArgs.hosts_dir)
    parser.add_argument("--seeds-dir", type=Path, default=CliArgs.seeds_dir)
    parser.add_argument("--exceptions-dir", type=Path, default=CliArgs.exceptions_dir)
    parser.add_argument("--whitelist", type=Path, default=CliArgs.whitelist)
    parser.add_argument("--directory-url", action="append", default=[])
    parser.add_argument("--seed-file", type=Path)
    parser.add_argument("--no-public-indexes", action="store_true")
    parser.add_argument("--requests", type=int, default=400)
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--pages-per-domain", type=int, default=4)
    parser.add_argument("--propose", action="store_true")
    args = parser.parse_args(argv, namespace=CliArgs())
    if args.list_categories:
        for name in sorted(PROFILES):
            print(name)
        return 0
    if not args.category:
        parser.error("--category is required (or pass --list-categories)")
    setup_logging()
    profile = PROFILES[args.category]
    output_dir = args.output_dir or (PROJECT_ROOT / "downloads" / f"{profile.category}-discovery")
    state_path = output_dir / "crawl-state.sqlite"
    skip_hosts: set[str] = set()
    for path in (
        args.hosts_dir / f"{profile.category}.txt",
        args.seeds_dir / profile.resolved_seed_filename,
        args.exceptions_dir / profile.resolved_exceptions_filename,
        args.whitelist,
    ):
        if path.is_file():
            skip_hosts.update(iter_domains(path))
    seed_hosts: set[str] = (
        set(iter_domains(args.seed_file)) if args.seed_file and args.seed_file.is_file() else set()
    )
    crawler = CategoryCrawler(
        profile,
        RunnerConfig(
            state_path=state_path,
            max_requests=args.requests,
            max_seconds=args.seconds,
            max_depth=args.depth,
            max_pages_domain=args.pages_per_domain,
            concurrency=args.workers,
        ),
        skip_hosts=skip_hosts,
    )
    try:
        crawler.seed(
            hosts=seed_hosts,
            directories=tuple(args.directory_url or []),
            with_public_indexes=not args.no_public_indexes,
        )
        candidates, stats = crawler.run()
    finally:
        crawler.close()
    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_lines(
        output_dir / "candidates.jsonl",
        (
            json.dumps(
                {
                    "hostname": item.hostname,
                    "category": item.category,
                    "review_eligible": item.review_eligible,
                    "homepage_verified": item.homepage_verified,
                    "verified_pages": item.verified_pages,
                    "distinct_titles": item.distinct_titles,
                    "reason": item.reason,
                    "evidence_urls": list(item.evidence_urls),
                    "signals": list(item.signals),
                },
                sort_keys=True,
            )
            for item in candidates
        ),
    )
    atomic_write_lines(output_dir / "summary.json", [json.dumps(stats, sort_keys=True)])
    report_path = output_dir / "crawl-report.sqlite"
    write_category_report(report_path, candidates=candidates, stats=stats)
    atomic_write_lines(
        output_dir / "report.md",
        render_category_report_markdown(report_path).splitlines(),
    )
    if args.propose:
        proposed = propose_category_seeds(
            candidates,
            seed_file=args.seeds_dir / profile.resolved_seed_filename,
            excluded_files=(
                args.whitelist,
                args.exceptions_dir / profile.resolved_exceptions_filename,
                args.hosts_dir / f"{profile.category}.txt",
            ),
            pr_body_path=output_dir / "pr-body.md",
            category=profile.category,
        )
        logger.info("%s: proposed %d new review-eligible host(s)", profile.category, len(proposed))
    logger.info("%s summary: %s", profile.category, stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
