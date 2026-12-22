"""Offline regression tests for incremental discovery and fair scheduling."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from ace_anime_discovery.anime_crawler import CrawlConfig, CrawlPage, Frontier, WebCrawler
from ace_anime_discovery.anime_discovery import Evidence
from ace_anime_discovery.anime_search import search_queries


def test_priority_queue_does_not_starve_other_hosts(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "frontier.sqlite")
    try:
        for i in range(450):
            assert frontier.add(
                f"https://priority.example.org/page/{i}", depth=1,
                source="index", priority=90
            )
        for i in range(7):
            assert frontier.add(
                f"https://other{i}.example.org/", depth=0,
                source="search", priority=10
            )
        first = frontier.claim(12, max_pages_domain=1)
        assert len(first) == 8
        assert len({page.url.split("/")[2] for page in first}) == 8
        for page in first:
            frontier.complete(page)
        assert frontier.claim(12, max_pages_domain=1) == []
    finally:
        frontier.close()


def test_successful_urls_are_refreshed_only_when_due(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    frontier = Frontier(path)
    assert frontier.add("https://anime.example.org/", depth=0, source="catalog")
    page = frontier.claim(1, 3)[0]
    frontier.complete(page)
    assert frontier.claim(1, 3) == []
    frontier.close()

    resumed = Frontier(path)
    assert resumed.claim(1, 3) == []
    resumed.conn.execute(
        "UPDATE frontier SET next_check=1 WHERE url=?", (page.url,)
    )
    assert resumed.claim(1, 3) == [page]
    resumed.complete(page, "http-503")
    assert resumed.claim(1, 3) == []
    resumed.close()


def test_migrate_legacy_state_without_dropping_urls(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE frontier (
          url TEXT PRIMARY KEY, host TEXT NOT NULL, depth INTEGER NOT NULL,
          priority INTEGER NOT NULL, source TEXT NOT NULL,
          kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
          error TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO frontier VALUES(
          'https://old.example.org/', 'old.example.org', 0,
          50, 'catalog', 'lead', 'done', ''
        );
    """)
    db.close()
    frontier = Frontier(path)
    try:
        assert frontier.claim(1, 3)[0].url == "https://old.example.org/"
        assert frontier.search_cursor() == 0
        frontier.advance_search_cursor(24)
        assert frontier.search_cursor() == 24
    finally:
        frontier.close()


def test_seed_scheduler_advances_across_runs(tmp_path: Path) -> None:
    path = tmp_path / "seeds.sqlite"
    sources = [
        Evidence(f"reader{i}.example.org", None, "manga", ("en",), "catalog",
                 None, "reader", "baseUrl") for i in range(10)
    ]
    config = CrawlConfig(path, max_seed_hosts=3, max_browser=0)
    first = WebCrawler(config)
    try:
        first.seed(sources, with_public_indexes=False)
        assert len(first.frontier.seen_hosts()) == 3
    finally:
        first.close()
    second = WebCrawler(config)
    try:
        second.seed(sources, with_public_indexes=False)
        assert len(second.frontier.seen_hosts()) == 6
    finally:
        second.close()


def test_search_cursor_rotates_languages_and_topics() -> None:
    initial = list(search_queries(max_queries=16))
    next_batch = list(search_queries(max_queries=16, start_index=16))
    assert initial != next_batch


def test_rechecking_homepage_replaces_stale_evidence(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "evidence.sqlite")
    try:
        evidence = Evidence("manga.example.org", "Manga", "manga", (),
                            "site-homepage", None, "web-lead",
                            "html-title-description", "https://manga.example.org/")
        frontier.evidence(evidence)
        assert len(frontier.records()) == 1
        frontier.clear_homepage_evidence("manga.example.org")
        assert frontier.records() == []
    finally:
        frontier.close()


def test_joined_backlog_rotates_and_is_not_published(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_discovery import classify

    hosts = [f"joined{i}.example.org" for i in range(6)]
    path = tmp_path / "joined.sqlite"
    config = CrawlConfig(path, max_seed_hosts=0, max_joined_hosts=2,
                         max_browser=0)
    first = WebCrawler(config)
    try:
        first.seed_joined(hosts)
        assert first.frontier.joined_cursor() == 2
        assert len(first.frontier.seen_hosts()) == 2
        evidence = first.frontier.records()
        assert all(row.repository == "joined-candidate" for row in evidence)
        rows, approved = classify(evidence, set(hosts), set(), set(), set())
        assert len(rows) == 2
        assert approved == set()
        assert all(row["review_eligible"] is False for row in rows)
    finally:
        first.close()

    second = WebCrawler(config)
    try:
        second.seed_joined(hosts)
        assert second.frontier.joined_cursor() == 4
        assert len(second.frontier.seen_hosts()) == 4
    finally:
        second.close()


def test_joined_site_homepage_is_not_independent_verification(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_discovery import classify

    crawl = WebCrawler(CrawlConfig(tmp_path / "verified.sqlite",
                                   max_joined_hosts=1, max_browser=0))
    try:
        crawl.seed_joined(["mangareader.example.org"])
        crawl.frontier.evidence(Evidence(
            "mangareader.example.org", "Manga Reader", "manga", ("it",),
            "site-homepage", None, "web-lead", "html-title-description",
            "https://mangareader.example.org/"
        ))
        ledger, approved = classify(crawl.frontier.records(),
                                    {"mangareader.example.org"}, set(), set(), set())
        assert ledger[0]["status"] == "review"
        assert ledger[0]["verification_method"] == "website-observed"
        assert ledger[0]["review_eligible"] is False
        assert approved == set()
    finally:
        crawl.close()


def test_joined_website_only_candidate_cannot_reach_pr(tmp_path: Path) -> None:
    import json

    from ace_anime_discovery.anime_discovery import classify
    from ace_anime_discovery.propose_anime_sites import propose_sites

    host = "site.example.org"
    evidence = [
        Evidence(host, None, "unknown", (), "joined-candidate", None,
                 "web-lead", "domain", "newedgex-joined"),
        Evidence(host, "Site", "manga", (), "site-homepage", None,
                 "web-lead", "html-title-description", f"https://{host}/"),
    ]
    ledger, approved = classify(evidence, {host}, set(), set(), set())
    assert approved == set()
    path = tmp_path / "ledger.jsonl"
    path.write_text(json.dumps(ledger[0]) + "\n", encoding="utf-8")
    seeds = tmp_path / "seeds.txt"
    seeds.write_text("", encoding="utf-8")
    pro = tmp_path / "pro.txt"
    pro.write_text("", encoding="utf-8")
    accepted = propose_sites(path, seeds, pro, tmp_path / "whitelist.txt",
                             tmp_path / "exclusions.txt", tmp_path / "pr.md")
    assert accepted == []
    assert seeds.read_text(encoding="utf-8") == ""


def test_joined_homepage_requires_more_than_incidental_blog_reference(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse

    def get(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(200, "text/plain", b"User-agent: *\nAllow: /\n")
        if url.endswith("/sitemap.xml"):
            return PageResponse(404, "text/plain", b"")
        return PageResponse(200, "text/html", (
            b"<title>General news</title><body>Today we discussed manga"
            b" in an article.</body>"
        ))

    crawl = WebCrawler(CrawlConfig(tmp_path / "safe.sqlite", max_browser=0,
                                   delay=0, max_joined_hosts=1), fetch=get)
    try:
        crawl.seed_joined(["news.example.org"])
        result = crawl.run()
        assert result["websites_verified"] == 0
        assert not any(row.repository == "site-homepage"
                       for row in crawl.frontier.records())
    finally:
        crawl.close()


def test_interrupted_evidence_write_requeues_page(tmp_path: Path) -> None:
    import pytest
    from typing import cast
    from ace_anime_discovery.anime_crawler import InspectedPage

    path = tmp_path / "interrupted.sqlite"
    crawler = WebCrawler(CrawlConfig(path, max_browser=0))
    assert crawler.frontier.add("https://manga.example.org/", depth=0,
                                source="catalog")
    page = crawler.frontier.claim(1, 3)[0]
    original = crawler.frontier.evidence

    def interrupted(entry: Evidence) -> None:
        del entry
        raise OSError("filesystem or database write failed")

    crawler.frontier.evidence = interrupted  # type: ignore[method-assign]
    with pytest.raises(OSError):
        crawler._record(InspectedPage(page, "Manga", ("manga",), (), (), ()), None)  # pyright: ignore[reportPrivateUsage]
    crawler.frontier.evidence = original  # type: ignore[method-assign]
    state = cast(tuple[str] | None, crawler.frontier.conn.execute(
        "SELECT status FROM frontier WHERE url=?", (page.url,)
    ).fetchone())
    assert state == ("inflight",)
    crawler.close()

    resumed = Frontier(path)
    try:
        assert resumed.claim(1, 3) == [page]
    finally:
        resumed.close()


def test_joined_input_change_resets_cursor_and_keeps_seen_hosts(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import fingerprint_file

    source = tmp_path / "joined.txt"
    source.write_text("a.example.org\nb.example.org\nc.example.org\n", encoding="utf-8")
    fingerprint_a = fingerprint_file(source)
    frontier_path = tmp_path / "rotating.sqlite"
    config = CrawlConfig(frontier_path, max_joined_hosts=2, max_browser=0)
    first = WebCrawler(config)
    try:
        first.seed_joined(source.read_text(encoding="utf-8").splitlines(),
                          fingerprint=fingerprint_a)
        assert first.frontier.joined_cursor() == 2
        assert first.frontier.seen_hosts() == {"a.example.org", "b.example.org"}
    finally:
        first.close()
    source.write_text("new.example.org\na.example.org\nb.example.org\nc.example.org\n",
                      encoding="utf-8")
    second = WebCrawler(config)
    try:
        second.seed_joined(source.read_text(encoding="utf-8").splitlines(),
                           fingerprint=fingerprint_file(source))
        assert second.frontier.seen_hosts() == {
            "new.example.org", "a.example.org", "b.example.org", "c.example.org",
        }
        assert second.frontier.joined_cursor() == 4
    finally:
        second.close()


def test_robots_rate_policies_override_short_default_delay(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse

    for index, policy in enumerate(("Crawl-delay: 120", "Request-rate: 1/100")):
        def fetch(url: str, _budget: object, **_kw: object) -> PageResponse:
            assert url.endswith("/robots.txt")
            return PageResponse(200, "text/plain",
                                f"User-agent: *\n{policy}\nAllow: /".encode())
        web = WebCrawler(CrawlConfig(tmp_path / f"policy-{index}.sqlite",
                                     max_browser=0, delay=0.6), fetch=fetch)
        try:
            assert web._allowed("https://series.example.org/")  # pyright: ignore[reportPrivateUsage]
            assert web._host_delay["series.example.org"] >= (120 if index == 0 else 100)  # pyright: ignore[reportPrivateUsage]
        finally:
            web.close()


def test_failed_robots_fetch_is_cached_for_whole_run(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse

    seen: list[str] = []

    def fetch(url: str, _budget: object, **_kw: object) -> PageResponse:
        seen.append(url)
        return PageResponse(429, "text/plain", b"")

    web = WebCrawler(CrawlConfig(tmp_path / "limited.sqlite",
                                 max_browser=0, delay=0), fetch=fetch)
    try:
        assert not web._allowed("https://limited.example.org/a")  # pyright: ignore[reportPrivateUsage]
        assert not web._allowed("https://limited.example.org/b")  # pyright: ignore[reportPrivateUsage]
        assert seen == ["https://limited.example.org/robots.txt"]
        assert web._robots_failures["limited.example.org"] == "robots-rate-limited"  # pyright: ignore[reportPrivateUsage]
    finally:
        web.close()


def test_article_page_cannot_verify_generic_news_homepage(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse
    from ace_anime_discovery.anime_discovery import classify

    host = "news.example.org"

    def fetch(url: str, _budget: object, **_kw: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(200, "text/plain", b"User-agent: *\nAllow: /\n")
        if url.endswith("/sitemap.xml"):
            return PageResponse(200, "application/xml", (
                f"<urlset><url><loc>https://{host}/manga-article</loc></url></urlset>"
            ).encode())
        if url.endswith("/manga-article"):
            return PageResponse(200, "text/html",
                                b"<title>How manga changed modern media</title>")
        return PageResponse(200, "text/html", b"<title>General technology news</title>")

    web = WebCrawler(CrawlConfig(tmp_path / "news.sqlite", max_browser=0,
                                 delay=0, max_depth=2), fetch=fetch)
    try:
        web.seed_joined([host])
        web.run()
        evidence = web.frontier.records()
        # The old path/title heuristic emitted misleading internal evidence.
        # A news article without reader/viewer structure must now fail closed.
        assert not any(item.repository == "site-internal-page" for item in evidence)
        assert not any(item.repository == "site-homepage" for item in evidence)
        ledger, approved = classify(evidence, {host}, set(), set(), set())
        assert ledger[0]["review_eligible"] is False
        assert approved == set()
    finally:
        web.close()


def test_root_429_invalidates_previous_homepage_evidence(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse
    from ace_anime_discovery.anime_discovery import classify

    host = "site.example.org"

    def fetch(url: str, _budget: object, **_kw: object) -> PageResponse:
        assert url.endswith("/robots.txt")
        return PageResponse(429, "text/plain", b"")

    web = WebCrawler(CrawlConfig(tmp_path / "denied.sqlite", max_browser=0,
                                 delay=0), fetch=fetch)
    try:
        web.seed_joined([host])
        web.frontier.evidence(Evidence(host, "Manga", "manga", (),
                                      "site-homepage", None, "web-lead",
                                      "html-title-description", f"https://{host}/"))
        assert any(e.repository == "site-homepage" for e in web.frontier.records())
        web.run()
        records = web.frontier.records()
        assert not any(e.repository == "site-homepage" for e in records)
        ledger, approved = classify(records, {host}, set(), set(), set())
        assert ledger[0]["review_eligible"] is False
        assert approved == set()
    finally:
        web.close()


def test_due_rechecks_are_not_starved_by_new_hosts(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "fair-rechecks.sqlite")
    try:
        due_host = "old.example.org"
        assert frontier.add(f"https://{due_host}/", depth=0,
                            source="catalog", priority=20)
        old = frontier.claim(1, 3)[0]
        frontier.complete(old)
        frontier.conn.execute(
            "UPDATE frontier SET next_check=1 WHERE url=?", (old.url,)
        )
        for i in range(15):
            assert frontier.add(f"https://new{i}.example.org/", depth=0,
                                source="search", priority=80)
        selected = [frontier.claim(1, 3)[0] for _ in range(4)]
        assert old in selected
        for page in selected:
            frontier.complete(page)
    finally:
        frontier.close()


def test_unicode_query_is_safe_http_request_target() -> None:
    from ace_anime_discovery.anime_crawler import normalize_url

    url = normalize_url(
        "https://reader.example.org/search?chapter=漫画&lang=ja&utm_source=ignored"
    )
    assert url == (
        "https://reader.example.org/search?chapter=%E6%BC%AB%E7%94%BB&lang=ja"
    )
    assert url.encode("ascii")


def test_legacy_evidence_with_unknown_age_is_not_fresh(tmp_path: Path) -> None:
    db = tmp_path / "old-evidence.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE evidence(
                host TEXT NOT NULL, category TEXT NOT NULL, repository TEXT NOT NULL,
                field TEXT NOT NULL, origin TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(host,category,repository,field,origin)
            );
        """)
        conn.execute(
            "INSERT INTO evidence VALUES(?,?,?,?,?,?)",
            ("old.example.org", "manga", "site-homepage", "html-title-description",
             "https://old.example.org/", "{}"),
        )
    migrated = Frontier(db)
    try:
        assert migrated.records() == []
        migrated.evidence(Evidence(
            "old.example.org", "Manga", "manga", (), "site-homepage",
            None, "web-lead", "html-title-description", "https://old.example.org/"
        ))
        assert len(migrated.records()) == 1
    finally:
        migrated.close()


def test_sources_receive_fair_homepage_slots_with_adversarial_hostnames(
    tmp_path: Path,
) -> None:
    """A huge alphabetically early catalog cannot starve late search leads."""
    frontier = Frontier(tmp_path / "source-fairness.sqlite")
    try:
        for i in range(40):
            assert frontier.add(
                f"https://a-catalog-{i:03d}.example.org/", depth=0,
                source="catalog", priority=65,
            )
        for i in range(40):
            assert frontier.add(
                f"https://z-search-{i:03d}.example.org/", depth=0,
                source="brave-search:en", priority=50,
            )
        selected = [frontier.claim(1, 1)[0] for _ in range(10)]
        sources = [page.source for page in selected]
        assert sources[0] == "catalog"  # Initial priority is honored.
        assert sources.count("catalog") >= 3
        assert sources.count("brave-search:en") >= 3
        assert all(page.url.startswith("https://") for page in selected)
    finally:
        frontier.close()


def test_source_rotation_survives_restart_without_losing_priority(
    tmp_path: Path,
) -> None:
    path = tmp_path / "source-resume.sqlite"
    first = Frontier(path)
    try:
        for i in range(6):
            assert first.add(f"https://a-{i}.example.org/", depth=0,
                             source="catalog", priority=60)
            assert first.add(f"https://z-{i}.example.org/", depth=0,
                             source="brave-search:en", priority=50)
        page = first.claim(1, 1)[0]
        assert page.source == "catalog"
        first.complete(page)
    finally:
        first.close()
    reopened = Frontier(path)
    try:
        # No inflight pages remain; both source-rotation and per-lane cursors
        # should survive without resetting a previously completed page.
        next_page = reopened.claim(1, 1)[0]
        assert next_page.source == "brave-search:en"
        assert next_page.url != page.url
    finally:
        reopened.close()


def test_joined_backlog_cannot_starve_high_value_sources(tmp_path: Path) -> None:
    """Thousands of pending joined-candidate rows must not starve catalog/redirect/internal."""
    frontier = Frontier(tmp_path / "joined-starvation.sqlite", max_joined_attempts=3)
    try:
        for i in range(500):
            assert frontier.add(
                f"https://aaa-joined-{i:04d}.example.org/", depth=0,
                source="joined-candidate", priority=20,
            )
        assert frontier.add(
            "https://zzz-catalog.example.org/", depth=0,
            source="catalog", priority=35,
        )
        assert frontier.add(
            "https://zzz-redirect.example.org/", depth=1,
            source="redirect:seed.example.org", priority=85,
        )
        assert frontier.add(
            "https://zzz-search.example.org/", depth=0,
            source="brave-search:en", priority=85,
        )
        assert frontier.add(
            "https://zzz-internal.example.org/manga/alpha", depth=1,
            source="internal:zzz-internal.example.org", priority=80,
        )

        claimed: list[CrawlPage] = []
        while batch := frontier.claim(4, max_pages_domain=2):
            claimed.extend(batch)
            for page in batch:
                frontier.complete(page)

        sources = [page.source for page in claimed]
        first_four = set(sources[:4])
        assert "redirect:seed.example.org" in first_four
        assert "catalog" in first_four
        assert "brave-search:en" in first_four
        assert "internal:zzz-internal.example.org" in first_four
        # joined-candidate is strictly capped at max_joined_attempts=3.
        assert sources.count("joined-candidate") == 3
        assert frontier.joined_attempts_this_run == 3
    finally:
        frontier.close()


def test_joined_attempt_cap_zero_and_recheck_enforcement(tmp_path: Path) -> None:
    """max_joined_attempts=0 blocks both new and due recheck joined-candidate claims."""
    path = tmp_path / "joined-cap.sqlite"
    frontier = Frontier(path, max_joined_attempts=1)
    try:
        assert frontier.add("https://j1.example.org/", depth=0, source="joined-candidate")
        assert frontier.add("https://j2.example.org/", depth=0, source="joined-candidate")
        first = frontier.claim(2, max_pages_domain=1)
        assert len(first) == 1
        frontier.complete(first[0])
        frontier.conn.execute("UPDATE frontier SET next_check=1 WHERE url=?", (first[0].url,))
        assert frontier.claim(2, max_pages_domain=1) == []
    finally:
        frontier.close()

    reopened = Frontier(path, max_joined_attempts=0)
    try:
        assert reopened.claim(4, max_pages_domain=2) == []
        assert reopened.joined_attempts_this_run == 0
    finally:
        reopened.close()


def test_crawler_respects_max_joined_attempts_config(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse

    fetched: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        return PageResponse(404, "text/plain", b"")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "config-cap.sqlite",
            max_browser=0,
            delay=0,
            max_requests=50,
            max_joined_hosts=10,
            max_joined_attempts=2,
        ),
        fetch=fetch,
    )
    try:
        crawler.seed_joined([f"j{i}.example.org" for i in range(6)])
        stats = crawler.run()
        current = stats["current_run"]
        assert isinstance(current, dict)
        assert current["joined_attempts"] == 2
        assert current["max_joined_attempts"] == 2
    finally:
        crawler.close()
    homepage_fetches = [u for u in fetched if not u.endswith("/robots.txt")]
    assert len(homepage_fetches) == 2


def test_redirect_inherits_parent_source_class_and_priority(tmp_path: Path) -> None:
    from typing import cast

    from ace_anime_discovery.anime_crawler import PageResponse, _scheduler_source_class
    from ace_anime_discovery.anime_diagnostics import source_group
    from ace_anime_discovery.frontier import redirect_source_and_priority

    assert redirect_source_and_priority("joined-candidate", "j.example.org") == ("redirect:joined:j.example.org", 20)
    assert redirect_source_and_priority("outbound:s.example.org", "o.example.org") == ("redirect:outbound:o.example.org", 50)
    assert redirect_source_and_priority("catalog", "c.example.org") == ("redirect:catalog:c.example.org", 35)
    assert redirect_source_and_priority("brave-search:en", "b.example.org") == ("redirect:brave-search:b.example.org", 75)
    assert redirect_source_and_priority("redirect:joined:a.example.org", "b.example.org") == ("redirect:joined:b.example.org", 20)
    assert redirect_source_and_priority("other-source", "x.example.org") == ("redirect:x.example.org", 30)

    assert _scheduler_source_class("redirect:joined:j.example.org") == "joined-candidate"
    assert _scheduler_source_class("redirect:outbound:o.example.org") == "outbound"
    assert _scheduler_source_class("redirect:catalog:c.example.org") == "catalog"
    assert source_group("redirect:joined:j.example.org") == "redirect"

    # End-to-end: redirect from joined-candidate keeps low priority & joined cap.
    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if url == "https://old-joined.example.org/":
            return PageResponse(301, "text/html", b"", "https://new-joined.example.org/")
        return PageResponse(200, "text/html", b"<title>Other</title>")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "redir-inherit.sqlite",
            max_browser=0,
            delay=0,
            max_requests=10,
            max_joined_attempts=1,
            concurrency=1,
        ),
        fetch=fetch,
    )
    try:
        assert crawler.frontier.add("https://old-joined.example.org/", depth=0, source="joined-candidate", priority=20)
        crawler.run()
        row = cast(
            tuple[str, int, str] | None,
            crawler.frontier.conn.execute(
                "SELECT source, priority, status FROM frontier WHERE url='https://new-joined.example.org/'"
            ).fetchone(),
        )
        assert row == ("redirect:joined:old-joined.example.org", 20, "pending")
    finally:
        crawler.close()


def test_joined_and_outbound_redirects_respect_parent_caps(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "redir-caps.sqlite", max_joined_attempts=1, max_outbound_attempts=1)
    try:
        frontier.add("https://rj1.example.org/", depth=1, source="redirect:joined:a.example.org", priority=20)
        frontier.add("https://rj2.example.org/", depth=1, source="redirect:joined:b.example.org", priority=20)
        frontier.add("https://ro1.example.org/", depth=1, source="redirect:outbound:a.example.org", priority=50)
        frontier.add("https://ro2.example.org/", depth=1, source="redirect:outbound:b.example.org", priority=50)
        frontier.add("https://cat.example.org/", depth=0, source="catalog", priority=35)

        claimed: list[str] = []
        while batch := frontier.claim(4, max_pages_domain=1):
            for page in batch:
                claimed.append(page.source)
                frontier.complete(page)

        assert sum(s.startswith("redirect:joined:") for s in claimed) == 1
        assert sum(s.startswith("redirect:outbound:") for s in claimed) == 1
        assert "catalog" in claimed
    finally:
        frontier.close()


def test_robots_cache_persists_across_crawler_restarts(tmp_path: Path) -> None:
    from ace_anime_discovery.anime_crawler import PageResponse

    state = tmp_path / "robots-persist.sqlite"
    host = "cached.example.org"
    first_calls: list[str] = []

    def fetch_first(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        first_calls.append(url)
        if url.endswith("/robots.txt"):
            return PageResponse(
                200, "text/plain",
                b"User-agent: *\nCrawl-delay: 3\nDisallow: /secret\nAllow: /\n",
            )
        return PageResponse(200, "text/html", b"<title>Home</title>")

    c1 = WebCrawler(
        CrawlConfig(state, report_path=tmp_path / "r1.sqlite", max_browser=0, delay=0, concurrency=1),
        fetch=fetch_first,
    )
    try:
        assert c1.frontier.add(f"https://{host}/", depth=0, source="catalog")
        c1.run()
    finally:
        c1.close()
    assert f"https://{host}/robots.txt" in first_calls

    second_calls: list[str] = []

    def fetch_second(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        second_calls.append(url)
        if url.endswith("/robots.txt"):
            raise AssertionError("robots.txt should be served from SQLite cache")
        return PageResponse(200, "text/html", b"<title>Page</title>")

    c2 = WebCrawler(
        CrawlConfig(state, report_path=tmp_path / "r2.sqlite", max_browser=0, delay=0, concurrency=1),
        fetch=fetch_second,
    )
    try:
        assert c2._host_delay[host] == 3.0  # pyright: ignore[reportPrivateUsage]
        assert c2._allowed(f"https://{host}/public")  # pyright: ignore[reportPrivateUsage]
        assert not c2._allowed(f"https://{host}/secret")  # pyright: ignore[reportPrivateUsage]
        assert second_calls == []
    finally:
        c2.close()
