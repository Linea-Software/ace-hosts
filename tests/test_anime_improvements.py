"""Offline regression tests for modularization and anime discovery improvements."""
from __future__ import annotations

import time
from pathlib import Path
from typing import cast

from ace_anime_discovery.anime_content_verification import verify_content_page
from ace_anime_discovery.anime_crawler import (
    CrawlConfig,
    Frontier,
    PageResponse,
    WebCrawler,
    ranked_links,
)
from ace_anime_discovery.anime_discovery import CATALOGS, Evidence, classify, parse_catalog
from ace_anime_discovery.taxonomy import has_topical_hostname_hint


def _html(title: str, body: str, *, head: str = "") -> str:
    return f"<html><head><title>{title}</title>{head}</head><body>{body}</body></html>"


def test_anime_series_page_with_episode_links_verifies() -> None:
    body = (
        "<h1>Starlight Odyssey</h1>"
        '<a href="/watch/starlight-odyssey-ep-1">Episode 1</a>'
        '<a href="/watch/starlight-odyssey-ep-2">Episode 2</a>'
        '<a href="/watch/starlight-odyssey-ep-3">Episode 3</a>'
    )
    result = verify_content_page(
        _html("Starlight Odyssey — Watch Anime", body),
        "https://stream.example.org/anime/starlight-odyssey",
    )
    assert result.verified
    assert result.codes == ("verified_series_chapters",)
    assert "anime" in result.categories
    assert "onsite_chapter_episode_links" in result.positive_signals


def test_anime_episode_page_with_js_player_container_verifies() -> None:
    body = (
        '<div id="video-player" data-embed="https://cdn.example.net/e/42"></div>'
        '<a href="/watch/starlight-ep-2">Ep 2</a>'
    )
    result = verify_content_page(
        _html("Starlight Ep 1 Sub", body),
        "https://stream.example.org/watch/starlight-ep-1",
        homepage_categories=("anime",),
    )
    assert result.verified
    assert result.codes == ("verified_episode",)
    assert "playable_video" in result.positive_signals

    # Editorial/commerce vetoes remain authoritative even with player markup.
    vetoed = verify_content_page(
        _html("Starlight Ep 1 Review", body),
        "https://blog.example.org/news/starlight-ep-1",
        homepage_categories=("anime",),
    )
    assert not vetoed.verified
    assert "editorial_page" in vetoed.negative_signals


def test_homepage_categories_persist_across_crawler_runs(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite"
    host = "animehub.example.org"

    def fetch_run1(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"Not Found")
        if url.endswith("/sitemap.xml"):
            return PageResponse(404, "text/plain", b"Not Found")
        if url == f"https://{host}/":
            return PageResponse(
                200, "text/html",
                b"<title>AnimeHub - Watch Anime Online</title>"
                + b'<a href="/watch/aurora-ep-1">Aurora Ep 1</a>'
                + b'<a href="/watch/nebula-ep-1">Nebula Ep 1</a>',
            )
        raise AssertionError(f"unexpected fetch in run 1: {url}")

    # Run 1 inspects only the homepage (max_pages_domain=1), queueing internal links.
    first = WebCrawler(
        CrawlConfig(
            state, report_path=tmp_path / "r1.sqlite",
            max_requests=10, max_pages_domain=1, max_depth=2,
            concurrency=1, delay=0, max_browser=0,
        ),
        fetch=fetch_run1,
    )
    try:
        assert first.frontier.add(f"https://{host}/", depth=0, source="brave-search:en")
        first.frontier.evidence(
            Evidence(
                host, "AnimeHub", "anime", ("en",), "brave-search", None, "web-lead", "url",
            )
        )
        first.run()
    finally:
        first.close()

    # Run 2 opens a fresh crawler and inspects internal pages whose titles do NOT
    # repeat the word "anime"; they must inherit homepage_categories from SQLite.
    def fetch_run2(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"Not Found")
        if url.endswith("/watch/aurora-ep-1"):
            return PageResponse(
                200, "text/html",
                b'<title>Aurora Ep 1</title><div id="video-player" data-video="1"></div>',
            )
        if url.endswith("/watch/nebula-ep-1"):
            return PageResponse(
                200, "text/html",
                b'<title>Nebula Ep 1</title><div class="anime-player"></div>',
            )
        raise AssertionError(f"unexpected fetch in run 2: {url}")

    second = WebCrawler(
        CrawlConfig(
            state, report_path=tmp_path / "r2.sqlite",
            max_requests=20, max_pages_domain=3, max_depth=2,
            concurrency=1, delay=0, max_browser=0,
        ),
        fetch=fetch_run2,
    )
    try:
        second.run()
        records = second.frontier.records()
    finally:
        second.close()

    ledger, _approved = classify(records, set(), set(), set(), set())
    row = next(item for item in ledger if item["hostname"] == host)
    assert row["onsite_content_pages"] == 2
    assert row["review_eligible"] is True
    assert row["eligibility_path"] == "web-original"


def test_robots_cross_host_redirect_stays_fail_closed_and_queues_target(tmp_path: Path) -> None:
    old = "old-stream.example.org"
    new = "www.old-stream.example.org"
    fetched: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        if url == f"https://{old}/robots.txt":
            return PageResponse(301, "text/plain", b"", f"https://{new}/robots.txt")
        if url == f"https://{new}/robots.txt":
            return PageResponse(200, "text/plain", b"User-agent: *\nAllow: /\n")
        if url == f"https://{new}/sitemap.xml":
            return PageResponse(404, "text/plain", b"")
        if url == f"https://{new}/":
            return PageResponse(
                200, "text/html",
                b"<title>Watch Anime Online</title>"
                + b'<a href="/anime/crimson-blade">Crimson Blade</a>'
                + b'<a href="/anime/silver-moon">Silver Moon</a>',
            )
        if url == f"https://{new}/anime/crimson-blade":
            return PageResponse(
                200, "text/html",
                b"<title>Crimson Blade Anime</title>"
                + b'<a href="/watch/crimson-ep-1">Episode 1</a>'
                + b'<a href="/watch/crimson-ep-2">Episode 2</a>',
            )
        if url == f"https://{new}/anime/silver-moon":
            return PageResponse(
                200, "text/html",
                b"<title>Silver Moon Anime</title>"
                + b'<a href="/watch/silver-ep-1">Episode 1</a>'
                + b'<a href="/watch/silver-ep-2">Episode 2</a>',
            )
        raise AssertionError(f"unexpected fetch: {url}")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "state.sqlite", report_path=tmp_path / "report.sqlite",
            max_requests=30, max_pages_domain=4, max_depth=2,
            concurrency=1, delay=0, max_browser=0,
        ),
        fetch=fetch,
    )
    try:
        assert crawler.frontier.add(f"https://{old}/", depth=0, source="joined-candidate")
        crawler.run()
        records = crawler.frontier.records()
    finally:
        crawler.close()

    # Old host remained fail-closed (homepage never requested).
    assert f"https://{old}/" not in fetched
    # Target host was independently robots-checked, crawled, and qualified as web-original.
    assert f"https://{new}/robots.txt" in fetched
    assert f"https://{new}/" in fetched
    ledger, _approved = classify(records, set(), set(), set(), set())
    row = next(item for item in ledger if item["hostname"] == new)
    assert row["review_eligible"] is True
    assert row["eligibility_path"] == "web-original"


def test_skip_hosts_prevents_crawling_already_in_pro_entries(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite"
    pro_host = "already-in-pro.example.org"
    fresh_host = "fresh-anime.example.org"

    frontier = Frontier(state)
    try:
        assert frontier.add(f"https://{pro_host}/anime/foo", depth=1, source=f"internal:{pro_host}", priority=90)
        assert frontier.add(f"https://{fresh_host}/", depth=0, source="catalog", priority=35)
    finally:
        frontier.close()

    fetched: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if url.endswith("/sitemap.xml"):
            return PageResponse(404, "text/plain", b"")
        return PageResponse(200, "text/html", b"<title>Fresh Anime</title>")

    crawler = WebCrawler(
        CrawlConfig(
            state, report_path=tmp_path / "report.sqlite",
            max_requests=20, max_pages_domain=3, concurrency=1, delay=0, max_browser=0,
        ),
        fetch=fetch,
        skip_hosts={pro_host},
    )
    try:
        crawler.run()
    finally:
        crawler.close()

    assert not any(pro_host in url for url in fetched)
    assert f"https://{fresh_host}/" in fetched


def test_robots_timeout_is_not_retried(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        calls.append(url)
        raise TimeoutError("timed out")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "timeout.sqlite", report_path=tmp_path / "report.sqlite",
            max_requests=10, concurrency=1, delay=0, max_browser=0,
        ),
        fetch=fetch,
    )
    try:
        assert crawler.frontier.add("https://dead-host.example.org/", depth=0, source="joined-candidate")
        crawler.run()
        assert crawler.retries == 0
    finally:
        crawler.close()

    assert calls == ["https://dead-host.example.org/robots.txt"]


def test_permanent_error_uses_longer_backoff_than_transient_error(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "backoff.sqlite")
    try:
        assert frontier.add("https://dead.example.org/", depth=0, source="joined-candidate")
        assert frontier.add("https://flaky.example.org/", depth=0, source="joined-candidate")
        pages = {page.url: page for page in frontier.claim(2, max_pages_domain=1)}
        now = time.time()
        frontier.complete(pages["https://dead.example.org/"], "robots-dns-error")
        frontier.complete(pages["https://flaky.example.org/"], "http-503")
        dead_next = cast(tuple[float], frontier.conn.execute(
            "SELECT next_check FROM frontier WHERE url='https://dead.example.org/'"
        ).fetchone())[0]
        flaky_next = cast(tuple[float], frontier.conn.execute(
            "SELECT next_check FROM frontier WHERE url='https://flaky.example.org/'"
        ).fetchone())[0]
        assert dead_next - now >= 6 * 86400
        assert 0.5 * 86400 <= flaky_next - now <= 1.5 * 86400
    finally:
        frontier.close()


def test_ranked_links_skips_non_content_routes_and_collapses_query_variants() -> None:
    markup = (
        '<a href="/genre/anime">Anime Genre</a>'
        '<a href="/tag/manga">Manga Tag</a>'
        '<a href="/news/anime-2026">Anime News</a>'
        '<a href="/shop/anime-figure">Anime Merch</a>'
        '<a href="/search?q=anime">Search Anime</a>'
        '<a href="/watch/hero-ep-1?server=1">Watch Hero Ep 1</a>'
        '<a href="/watch/hero-ep-1?server=2">Watch Hero Ep 1 Mirror</a>'
        '<a href="/watch/hero-ep-2">Watch Hero Ep 2</a>'
    )
    links = ranked_links(markup, "https://stream.example.org/", allow_opaque_internal=True)
    assert links == (
        "https://stream.example.org/watch/hero-ep-1?server=1",
        "https://stream.example.org/watch/hero-ep-2",
    )


def test_active_anime_catalogs_share_ecosystem_family_without_double_counting() -> None:
    by_name = {catalog.name: catalog for catalog in CATALOGS}
    assert by_name["yuzono-anime"].family == "aniyomi"
    assert by_name["mangayomi"].family == "mangayomi"
    assert by_name["mangayomi-novel"].family == "mangayomi"
    assert by_name["mangayomi-anime-kashrtx"].family == "mangayomi"
    assert by_name["mangayomi-anime-mallyd11"].family == "mangayomi"
    assert by_name["mangayomi-anime-swakshan"].family == "mangayomi"

    aniyomi_payload = [{"sources": [{"baseUrl": "https://animex.example.org", "name": "AnimeX", "lang": "en", "id": "1"}]}]
    yuzono_records = parse_catalog(aniyomi_payload, by_name["yuzono-anime"])
    old_aniyomi_records = parse_catalog(aniyomi_payload, by_name["aniyomi"])
    assert yuzono_records[0].category == "anime"

    # Appearing in both aniyomi and yuzono-anime is still 1 independent family.
    ledger, approved = classify(yuzono_records + old_aniyomi_records, set(), set(), set(), set())
    assert ledger[0]["independent_families"] == 1
    assert approved == set()

    mangayomi_payload = [{"baseUrl": "https://animey.example.org", "name": "AnimeY", "lang": "en", "id": 7}]
    m_records = parse_catalog(mangayomi_payload, by_name["mangayomi-anime-kashrtx"])
    m_alt_records = parse_catalog(mangayomi_payload, by_name["mangayomi-anime-mallyd11"])
    assert m_records[0].category == "anime"
    assert m_alt_records[0].category == "anime"
    m_ledger, m_approved = classify(m_records + m_alt_records, set(), set(), set(), set())
    assert m_ledger[0]["independent_families"] == 1
    assert m_approved == set()


def test_topical_hostname_hint_rejects_known_false_substrings() -> None:
    assert has_topical_hostname_hint("aniwatch.to")
    assert has_topical_hostname_hint("hianime.sx")
    assert has_topical_hostname_hint("scan-manga.com")
    assert not has_topical_hostname_hint("bienesraicesbucaramanga.com")
    assert not has_topical_hostname_hint("birdmangaluru.in")
    assert not has_topical_hostname_hint("biomangalica.com")


def test_pinned_http_client_caches_dns_within_ttl() -> None:
    from ace_anime_discovery.http_client import PinnedHttpClient

    calls = 0

    def resolver(host: str) -> tuple[str, ...]:
        nonlocal calls
        calls += 1
        assert host == "reader.example.org"
        return ("93.184.216.34",)

    client = PinnedHttpClient(dns_ttl=60.0, resolver=resolver)
    try:
        assert client.resolve("reader.example.org") == ("93.184.216.34",)
        assert client.resolve("reader.example.org") == ("93.184.216.34",)
        assert calls == 1
    finally:
        client.close()


def test_sitemap_skipped_on_non_topical_homepage_and_filtered_on_topical(tmp_path: Path) -> None:
    fetched: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if url == "https://generic.example.org/":
            return PageResponse(200, "text/html", b"<title>Bakery Shop</title>")
        if url == "https://manga.example.org/":
            return PageResponse(200, "text/html", b"<title>Read Manga Online</title>")
        if url == "https://manga.example.org/sitemap.xml":
            return PageResponse(
                200, "application/xml",
                b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                + b"<url><loc>https://manga.example.org/news/manga-update</loc></url>"
                + b"<url><loc>https://manga.example.org/genre/manga</loc></url>"
                + b"<url><loc>https://manga.example.org/manga/starlight</loc></url>"
                + b"</urlset>",
            )
        if url == "https://manga.example.org/manga/starlight":
            return PageResponse(200, "text/html", b"<title>Starlight Manga</title>")
        raise AssertionError(f"unexpected fetch: {url}")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "s.sqlite", report_path=tmp_path / "r.sqlite",
            max_requests=20, max_pages_domain=3, max_depth=1,
            concurrency=2, delay=0, max_browser=0,
        ),
        fetch=fetch,
    )
    try:
        crawler.frontier.add("https://generic.example.org/", depth=0, source="joined-candidate")
        crawler.frontier.add("https://manga.example.org/", depth=0, source="joined-candidate")
        crawler.run()
    finally:
        crawler.close()

    assert "https://generic.example.org/sitemap.xml" not in fetched
    assert "https://manga.example.org/sitemap.xml" in fetched
    assert "https://manga.example.org/manga/starlight" in fetched
    assert "https://manga.example.org/news/manga-update" not in fetched
    assert "https://manga.example.org/genre/manga" not in fetched


def test_robots_same_host_redirect_is_followed_and_loops_stop(tmp_path: Path) -> None:
    fetched: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        if url == "https://samehost.example.org/robots.txt":
            return PageResponse(301, "text/plain", b"", "/en/robots.txt")
        if url == "https://samehost.example.org/en/robots.txt":
            return PageResponse(200, "text/plain", b"User-agent: *\nAllow: /\n")
        if url == "https://samehost.example.org/":
            return PageResponse(200, "text/html", b"<title>Bakery</title>")
        if url == "https://loop.example.org/robots.txt":
            return PageResponse(302, "text/plain", b"", "/robots.txt")
        raise AssertionError(f"unexpected fetch: {url}")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "s.sqlite", report_path=tmp_path / "r.sqlite",
            max_requests=20, max_pages_domain=1, concurrency=1, delay=0, max_browser=0,
        ),
        fetch=fetch,
    )
    try:
        crawler.frontier.add("https://samehost.example.org/", depth=0, source="catalog")
        crawler.frontier.add("https://loop.example.org/", depth=0, source="catalog")
        crawler.run()
    finally:
        crawler.close()

    assert "https://samehost.example.org/en/robots.txt" in fetched
    assert "https://samehost.example.org/" in fetched
    assert "https://loop.example.org/" not in fetched


def test_continuous_scheduler_does_not_block_on_slow_host(tmp_path: Path) -> None:
    import threading

    fast_done = threading.Event()
    slow_started = threading.Event()
    finished_order: list[str] = []
    order_lock = threading.Lock()

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if "slow.example.org" in url:
            slow_started.set()
            fast_done.wait(timeout=3.0)
            with order_lock:
                finished_order.append("slow")
            return PageResponse(200, "text/html", b"<title>Slow</title>")
        slow_started.wait(timeout=3.0)
        with order_lock:
            finished_order.append(url.split("//", 1)[1].split(".", 1)[0])
        if url.startswith("https://fast2.example.org"):
            fast_done.set()
        return PageResponse(200, "text/html", b"<title>Fast</title>")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "s.sqlite", report_path=tmp_path / "r.sqlite",
            max_requests=20, max_pages_domain=1, concurrency=2, delay=0, max_browser=0,
        ),
        fetch=fetch,
    )
    try:
        crawler.frontier.add("https://slow.example.org/", depth=0, source="catalog", priority=90)
        crawler.frontier.add("https://fast1.example.org/", depth=0, source="catalog", priority=80)
        crawler.frontier.add("https://fast2.example.org/", depth=0, source="catalog", priority=70)
        crawler.run()
    finally:
        crawler.close()

    assert fast_done.is_set()
    assert finished_order.index("fast1") < finished_order.index("slow")
    assert finished_order.index("fast2") < finished_order.index("slow")


def test_picture_srcset_and_hydrated_next_data_verify_reader() -> None:
    picture_body = (
        '<div class="manga-reader">'
        '<picture><source srcset="https://cdn.example.org/p1.webp 1x, https://cdn.example.org/p1-2x.webp 2x">'
        '<img alt="page 1"></picture>'
        '<img srcset="https://cdn.example.org/p2.webp 1x">'
        "</div>"
    )
    pic_res = verify_content_page(
        _html("Starlight Manga Chapter 1", picture_body),
        "https://reader.example.org/manga/starlight/chapter-1",
    )
    assert pic_res.verified
    assert pic_res.codes == ("verified_reader",)

    next_payload = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"chapter":{"pages":["https://cdn.example.org/001.webp","https://cdn.example.org/002.webp"]}}}}'
        "</script>"
    )
    spa_res = verify_content_page(
        _html("Skyblade Manhwa Chapter 5", next_payload),
        "https://manhwa.example.org/series/skyblade/chapter-5",
    )
    assert spa_res.verified
    assert spa_res.codes == ("verified_reader",)
    assert "hydrated_reader_images" in spa_res.positive_signals

    # Commerce/editorial pages remain hard-vetoed even with hydrated image arrays.
    vetoed = verify_content_page(
        _html("Skyblade Manhwa Review", next_payload),
        "https://manhwa.example.org/blog/skyblade-review",
    )
    assert not vetoed.verified
    assert "editorial_page" in vetoed.negative_signals


def test_novel_container_with_substantial_chapter_prose_verifies() -> None:
    para = "The traveler crossed the misty ridge before dawn, carrying the sealed lantern and map. " * 3
    body = f'<div class="chapter-content"><p>{para}</p><p>{para}</p><p>{para}</p></div>'
    res = verify_content_page(
        _html("Ashen Crown - Chapter 14", body),
        "https://library.example.org/series/ashen-crown/chapter-14",
        homepage_categories=("manga",),
    )
    assert res.verified
    assert res.codes == ("verified_novel_chapter",)
    assert "webnovel" in res.categories

    # Short/editorial articles without chapter context still fail.
    blog_res = verify_content_page(
        _html("Ashen Crown - Release Date", body),
        "https://library.example.org/news/ashen-crown-release",
        homepage_categories=("manga",),
    )
    assert not blog_res.verified
    assert "editorial_page" in blog_res.negative_signals


def test_frontier_migration_prunes_stale_non_content_internal_urls(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "state.sqlite"
    first = Frontier(db)
    first.close()
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM run_state WHERE key='internal_route_filter_version'")
        conn.executemany(
            "INSERT OR REPLACE INTO frontier(url,host,depth,priority,source,kind,status) "
            + "VALUES(?,?,?,?,?,?,?)",
            [
                ("https://site.example.org/genre/manga", "site.example.org", 1, 80, "internal:site.example.org", "lead", "pending"),
                ("https://site.example.org/news/update", "site.example.org", 1, 80, "sitemap:site.example.org", "lead", "pending"),
                ("https://site.example.org/manga/starlight", "site.example.org", 1, 80, "internal:site.example.org", "lead", "pending"),
            ],
        )
    second = Frontier(db)
    try:
        remaining = {
            row[0] for row in cast(
                list[tuple[str]],
                second.conn.execute("SELECT url FROM frontier").fetchall(),
            )
        }
    finally:
        second.close()
    assert remaining == {"https://site.example.org/manga/starlight"}


def test_qualified_host_defers_extra_pending_internal_urls(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite"
    host = "qualified.example.org"
    frontier = Frontier(state)
    try:
        frontier.add(f"https://{host}/manga/ch-1", depth=1, source=f"internal:{host}", priority=80)
        frontier.add(f"https://{host}/manga/ch-2", depth=1, source=f"internal:{host}", priority=80)
        frontier.add(f"https://{host}/manga/ch-3", depth=1, source=f"internal:{host}", priority=80)
        frontier.evidence(Evidence(host, "Qualified Manga", "manga", ("en",), "site-homepage", None, "web-lead", "html-title-description", origin=f"https://{host}/"))
        frontier.evidence(Evidence(host, "Chapter One Title", "manga", ("en",), "site-internal-page", None, "web-lead", "verified-content-page", origin=f"https://{host}/manga/ch-1"))
        assert not frontier.is_host_qualified(host)
        frontier.evidence(Evidence(host, "Chapter Two Title", "manga", ("en",), "site-internal-page", None, "web-lead", "verified-content-page", origin=f"https://{host}/manga/ch-2"))
        assert frontier.is_host_qualified(host)
        assert frontier.defer_qualified_host_internal(host) == 3
        statuses = {
            row[0] for row in cast(
                list[tuple[str]],
                frontier.conn.execute("SELECT status FROM frontier WHERE host=?", (host,)).fetchall(),
            )
        }
        assert statuses == {"deferred"}
    finally:
        frontier.close()


def test_same_host_redirect_to_non_content_route_stops(tmp_path: Path) -> None:
    fetched: list[str] = []

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if url == "https://redir.example.org/manga/legacy-slug":
            return PageResponse(301, "text/html", b"", "/genre/manga")
        raise AssertionError(f"should not follow non-content redirect: {url}")

    crawler = WebCrawler(
        CrawlConfig(
            tmp_path / "redir.sqlite",
            report_path=tmp_path / "report.sqlite",
            max_requests=10,
            max_pages_domain=2,
            concurrency=1,
            delay=0,
            max_browser=0,
        ),
        fetch=fetch,
    )
    try:
        assert crawler.frontier.add(
            "https://redir.example.org/manga/legacy-slug",
            depth=1,
            source="internal:redir.example.org",
            priority=80,
        )
        stats = crawler.run()
        assert cast(dict[str, int], stats["errors"]).get("non-content-redirect") == 1
    finally:
        crawler.close()

    assert "https://redir.example.org/genre/manga" not in fetched


def test_outbound_attempt_cap_preserves_catalog_budget(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "outbound.sqlite", max_outbound_attempts=2)
    try:
        for i in range(5):
            frontier.add(
                f"https://out-{i}.example.org/",
                depth=1,
                source="outbound:seed.example.org",
                priority=55,
            )
        frontier.add("https://cat.example.org/", depth=0, source="catalog", priority=35)
        claimed: list[str] = []
        while batch := frontier.claim(2, max_pages_domain=1):
            for page in batch:
                claimed.append(page.source)
                frontier.complete(page)
    finally:
        frontier.close()

    assert claimed.count("outbound:seed.example.org") == 2
    assert "catalog" in claimed


def test_lane1_prioritizes_topical_homepages_without_verified_pages(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "lane1.sqlite")
    try:
        # Alphabetically earlier hosts without homepage evidence or already having 1 page.
        assert frontier.add(
            "https://aaa-no-home.example.org/manga/ch-1",
            depth=1, source="internal:aaa-no-home.example.org", priority=90,
        )
        assert frontier.add(
            "https://bbb-one-page.example.org/manga/ch-2",
            depth=1, source="internal:bbb-one-page.example.org", priority=90,
        )
        frontier.evidence(Evidence(
            "bbb-one-page.example.org", "One Page Manga", "manga", ("en",),
            "site-homepage", None, "web-lead", "html-title-description",
            origin="https://bbb-one-page.example.org/",
        ))
        frontier.evidence(Evidence(
            "bbb-one-page.example.org", "Chapter One Title", "manga", ("en",),
            "site-internal-page", None, "web-lead", "verified-content-page",
            origin="https://bbb-one-page.example.org/manga/ch-1",
        ))
        # Already-qualified host must not be picked ahead of incomplete hosts.
        assert frontier.add(
            "https://ccc-qualified.example.org/manga/ch-3",
            depth=1, source="internal:ccc-qualified.example.org", priority=95,
        )
        frontier.evidence(Evidence(
            "ccc-qualified.example.org", "Qualified Manga", "manga", ("en",),
            "site-homepage", None, "web-lead", "html-title-description",
            origin="https://ccc-qualified.example.org/",
        ))
        frontier.evidence(Evidence(
            "ccc-qualified.example.org", "First Chapter Title", "manga", ("en",),
            "site-internal-page", None, "web-lead", "verified-content-page",
            origin="https://ccc-qualified.example.org/manga/ch-1",
        ))
        frontier.evidence(Evidence(
            "ccc-qualified.example.org", "Second Chapter Title", "manga", ("en",),
            "site-internal-page", None, "web-lead", "verified-content-page",
            origin="https://ccc-qualified.example.org/manga/ch-2",
        ))
        # Topical homepage with zero verified content pages must be claimed first.
        assert frontier.add(
            "https://zzz-zero-pages.example.org/manga/ch-1",
            depth=1, source="internal:zzz-zero-pages.example.org", priority=50,
        )
        frontier.evidence(Evidence(
            "zzz-zero-pages.example.org", "Zero Pages Manga", "manga", ("en",),
            "site-homepage", None, "web-lead", "html-title-description",
            origin="https://zzz-zero-pages.example.org/",
        ))

        claimed = frontier.claim(4, max_pages_domain=1)
        urls = [page.url for page in claimed]
        assert urls[:2] == [
            "https://zzz-zero-pages.example.org/manga/ch-1",
            "https://bbb-one-page.example.org/manga/ch-2",
        ]
        assert set(urls[2:]) == {
            "https://aaa-no-home.example.org/manga/ch-1",
            "https://ccc-qualified.example.org/manga/ch-3",
        }
    finally:
        frontier.close()


def test_lane1_topical_priority_respects_max_pages_domain(tmp_path: Path) -> None:
    frontier = Frontier(tmp_path / "lane1-quota.sqlite")
    try:
        host = "topical.example.org"
        frontier.evidence(Evidence(
            host, "Topical Manga", "manga", ("en",),
            "site-homepage", None, "web-lead", "html-title-description",
            origin=f"https://{host}/",
        ))
        assert frontier.add(f"https://{host}/manga/ch-1", depth=1, source=f"internal:{host}", priority=80)
        assert frontier.add(f"https://{host}/manga/ch-2", depth=1, source=f"internal:{host}", priority=80)
        first = frontier.claim(1, max_pages_domain=1)
        assert len(first) == 1
        frontier.complete(first[0])
        assert frontier.claim(1, max_pages_domain=1) == []
    finally:
        frontier.close()
