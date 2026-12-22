"""Offline tests for streaming, ai-tools, and gambling crawlers."""
from __future__ import annotations

from pathlib import Path

from ace_category_crawlers.ai_tools import AI_TOOLS_PROFILE
from ace_category_crawlers.cli import PROFILES, main as cli_main
from ace_category_crawlers.gambling import GAMBLING_PROFILE
from ace_category_crawlers.streaming import STREAMING_PROFILE
from ace_discovery_core.html_helpers import parse_html
from ace_discovery_core.net import PageResponse
from ace_discovery_core.runner import CategoryCrawler, RunnerConfig, propose_category_seeds


def _html(title: str, body: str, *, head: str = "") -> str:
    return f"<html><head><title>{title}</title>{head}</head><body>{body}</body></html>"


def test_streaming_verifier_accepts_players_and_vetoes_news_and_shops() -> None:
    verifier = STREAMING_PROFILE.verifier
    home = parse_html(_html("CineStream - Watch Movies Online", "<h1>Stream Live TV</h1>"))
    assert verifier.verify_homepage(home, "https://cinestream.example.org/").verified

    ep = parse_html(_html(
        "Northern Lights - Watch Movie",
        '<div class="video-player"></div><video controls src="/stream/1.m3u8"></video>',
    ))
    res = verifier.verify_content_page(ep, "https://cinestream.example.org/watch/northern-lights", homepage_verified=True)
    assert res.verified
    assert "playable_media" in res.positive_signals

    news = parse_html(_html("Movie News: Box Office", '<video controls src="/clip.mp4"></video>'))
    assert not verifier.verify_content_page(news, "https://cinestream.example.org/news/box-office", homepage_verified=True).verified

    shop = parse_html(_html("Streaming Box Store", '<div class="video-player"></div>'))
    assert not verifier.verify_content_page(shop, "https://cinestream.example.org/shop/box", homepage_verified=True).verified


def test_ai_tools_verifier_accepts_interactive_app_and_vetoes_docs_and_news() -> None:
    verifier = AI_TOOLS_PROFILE.verifier
    home = parse_html(_html("PromptLab - AI Chat Assistant", "<h1>Generative AI Studio</h1>"))
    assert verifier.verify_homepage(home, "https://promptlab.example.org/").verified

    chat = parse_html(_html(
        "Chat Workspace",
        '<textarea placeholder="Ask AI anything..."></textarea><button>Send a message</button>',
    ))
    res = verifier.verify_content_page(chat, "https://promptlab.example.org/chat/general", homepage_verified=True)
    assert res.verified
    assert "interactive_prompt_ui" in res.positive_signals

    blog = parse_html(_html("AI Chat Tutorial", '<textarea placeholder="Ask AI"></textarea>'))
    assert not verifier.verify_content_page(blog, "https://promptlab.example.org/blog/tutorial", homepage_verified=True).verified

    docs = parse_html(_html("Model Docs", '<textarea placeholder="Prompt"></textarea>'))
    assert not verifier.verify_content_page(docs, "https://promptlab.example.org/docs/api", homepage_verified=True).verified


def test_gambling_verifier_strictly_vetoes_help_and_gov_sites() -> None:
    verifier = GAMBLING_PROFILE.verifier
    home = parse_html(_html("RoyalSpin - Online Casino & Sportsbook", "<p>18+ Gamble responsibly. Bet now.</p>"))
    assert verifier.verify_homepage(home, "https://royalspin.example.org/").verified

    slot = parse_html(_html(
        "Emerald Slots",
        "<p>Play now for real money. 18+ Gamble responsibly.</p>",
    ))
    res = verifier.verify_content_page(slot, "https://royalspin.example.org/slots/emerald", homepage_verified=True)
    assert res.verified

    # Help, rehab, helpline, and government domains must NEVER verify.
    rehab = parse_html(_html(
        "Gambling Addiction Support & Helpline",
        "<p>Problem gambling recovery and online casino self-exclusion. 18+</p>",
    ))
    assert not verifier.verify_homepage(rehab, "https://help.example.org/").verified
    assert not verifier.verify_content_page(rehab, "https://help.example.org/slots/help", homepage_verified=True).verified

    gov = parse_html(_html("Online Casino Licensing", "<p>Bet now 18+</p>"))
    assert not verifier.verify_homepage(gov, "https://regulator.gov.uk/").verified
    assert not verifier.verify_content_page(gov, "https://gamcare.example.org/casino/info", homepage_verified=True).verified


def test_end_to_end_category_crawler_requires_homepage_and_two_pages(tmp_path: Path) -> None:
    host = "streambox.example.org"

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if url.endswith("/sitemap.xml"):
            return PageResponse(404, "text/plain", b"")
        if url == f"https://{host}/":
            return PageResponse(
                200, "text/html",
                _html(
                    "StreamBox - Watch Movies Online",
                    '<a href="/watch/horizon">Watch Horizon</a>'
                    + '<a href="/watch/eclipse">Watch Eclipse</a>'
                    + '<a href="/news/review">Movie Review</a>',
                ).encode("utf-8"),
            )
        if url == f"https://{host}/watch/horizon":
            return PageResponse(
                200, "text/html",
                _html("Horizon (2026) - Stream", '<div class="video-player"></div>').encode("utf-8"),
            )
        if url == f"https://{host}/watch/eclipse":
            return PageResponse(
                200, "text/html",
                _html("Eclipse (2026) - Stream", '<video controls src="/e.mp4"></video>').encode("utf-8"),
            )
        raise AssertionError(f"unexpected fetch: {url}")

    crawler = CategoryCrawler(
        STREAMING_PROFILE,
        RunnerConfig(
            state_path=tmp_path / "state.sqlite",
            max_requests=20,
            max_seconds=60,
            max_depth=2,
            max_pages_domain=4,
            concurrency=2,
            delay=0,
        ),
        fetch=fetch,
    )
    try:
        crawler.seed(hosts=[host], with_public_indexes=False)
        candidates, stats = crawler.run()
    finally:
        crawler.close()

    assert stats["review_eligible"] == 1
    assert len(candidates) == 1
    assert candidates[0].hostname == host
    assert candidates[0].verified_pages == 2
    assert candidates[0].distinct_titles == 2

    seed_file = tmp_path / "seeds" / "streaming.txt"
    pr_body = tmp_path / "pr.md"
    proposed = propose_category_seeds(
        candidates,
        seed_file=seed_file,
        pr_body_path=pr_body,
        category="streaming",
    )
    assert proposed == [host]
    assert seed_file.read_text(encoding="utf-8").strip() == host
    assert "New review-eligible hosts proposed: **1**" in pr_body.read_text(encoding="utf-8")


def test_cli_lists_registered_categories(capsys: object) -> None:
    del capsys
    assert set(PROFILES) == {"streaming", "ai-tools", "gambling"}
    assert cli_main(["--list-categories"]) == 0


def test_category_redirect_inherits_parent_priority(tmp_path: Path) -> None:
    from ace_discovery_core.runner import _redirect_source_and_priority  # pyright: ignore[reportPrivateUsage]

    assert _redirect_source_and_priority("outbound:a.example.org", "b.example.org") == (
        "redirect:outbound:b.example.org", 40,
    )
    assert _redirect_source_and_priority("seed", "s.example.org") == (
        "redirect:seed:s.example.org", 55,
    )
    assert _redirect_source_and_priority("public-index", "dir.example.org") == (
        "redirect:public-index:dir.example.org", 60,
    )
    del tmp_path


def test_gambling_verifier_vetoes_edu_and_regulatory_domains() -> None:
    verifier = GAMBLING_PROFILE.verifier
    page = parse_html(_html("Online Casino Study", "<p>Sports betting odds 18+ Bet now</p>"))
    assert not verifier.verify_homepage(page, "https://research.university.edu/").verified
    assert not verifier.verify_homepage(page, "https://gaming.state.gov/").verified
    assert not verifier.verify_homepage(page, "https://commission.ac.uk/").verified
    assert not verifier.verify_content_page(page, "https://research.university.edu/casino/report", homepage_verified=True).verified
    assert not verifier.verify_content_page(page, "https://gaming.state.gov/betting/rules", homepage_verified=True).verified


def test_seed_dir_loader_streams_and_respects_skip_and_limit(tmp_path: Path) -> None:
    from ace_category_crawlers.cli import load_seed_dir_hosts

    seed_dir = tmp_path / "downloads" / "streaming"
    seed_dir.mkdir(parents=True)
    (seed_dir / ".ace-hosts-sources").write_text("hidden.example.org\n", encoding="utf-8")
    (seed_dir / "a.txt").write_text(
        "||alpha.example.org^\n0.0.0.0 skip.example.org\ngithub.com\nalpha.example.org\n",
        encoding="utf-8",
    )
    (seed_dir / "b.txt").write_text(
        "beta.example.org\ngamma.example.org\n",
        encoding="utf-8",
    )
    hosts = load_seed_dir_hosts(seed_dir, limit=2, skip_hosts={"skip.example.org"})
    assert hosts == ["alpha.example.org", "beta.example.org"]


def test_category_crawler_sitemap_discovery_is_topical_only(tmp_path: Path) -> None:
    fetched: list[str] = []
    host = "streamhub.example.org"

    def fetch(url: str, _budget: object, **_kwargs: object) -> PageResponse:
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return PageResponse(404, "text/plain", b"")
        if url == f"https://bakery.example.org/":
            return PageResponse(200, "text/html", _html("Local Bakery", "<h1>Bread</h1>").encode("utf-8"))
        if url == f"https://{host}/":
            return PageResponse(200, "text/html", _html("StreamHub - Watch Movies Online", "<h1>Streaming</h1>").encode("utf-8"))
        if url == f"https://{host}/sitemap.xml":
            return PageResponse(
                200, "application/xml",
                (
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    + f"<url><loc>https://{host}/news/movie-update</loc></url>"
                    + f"<url><loc>https://{host}/tag/movies</loc></url>"
                    + f"<url><loc>https://{host}/watch/solaris</loc></url>"
                    + "</urlset>"
                ).encode("utf-8"),
            )
        if url == f"https://{host}/watch/solaris":
            return PageResponse(
                200, "text/html",
                _html("Solaris - Stream", '<video controls src="/s.mp4"></video>').encode("utf-8"),
            )
        raise AssertionError(f"unexpected fetch: {url}")

    crawler = CategoryCrawler(
        STREAMING_PROFILE,
        RunnerConfig(
            state_path=tmp_path / "sitemap.sqlite",
            max_requests=20,
            max_seconds=60,
            max_depth=2,
            max_pages_domain=4,
            concurrency=2,
            delay=0,
        ),
        fetch=fetch,
    )
    try:
        crawler.seed(hosts=["bakery.example.org", host], with_public_indexes=False)
        candidates, stats = crawler.run()
    finally:
        crawler.close()

    assert "https://bakery.example.org/sitemap.xml" not in fetched
    assert f"https://{host}/sitemap.xml" in fetched
    assert f"https://{host}/watch/solaris" in fetched
    assert f"https://{host}/news/movie-update" not in fetched
    assert f"https://{host}/tag/movies" not in fetched
    funnel = stats["funnel"]
    assert isinstance(funnel, dict)
    assert funnel["sitemap_links_queued"] == 1
    assert any(c.hostname == host and c.verified_pages == 1 for c in candidates)


def test_category_crawler_brave_search_and_markdown_funnel(tmp_path: Path) -> None:
    import json

    from ace_category_crawlers.report import render_category_report_markdown, write_category_report

    calls: list[tuple[str, str]] = []

    def fetch(url: str, _budget: object, **kwargs: object) -> PageResponse:
        from typing import cast

        raw_headers = kwargs.get("headers")
        token = (
            cast(dict[str, str], raw_headers).get("X-Subscription-Token", "")
            if isinstance(raw_headers, dict)
            else ""
        )
        calls.append((url, token))
        if len(calls) == 1:
            payload = {
                "web": {
                    "results": [
                        {"url": "https://aistudio.example.org/chat", "title": "AI Studio"},
                        {"url": "http://insecure.example.org/", "title": "Ignored"},
                        {"url": "https://github.com/org/repo", "title": "Shared ignored"},
                    ]
                }
            }
            return PageResponse(200, "application/json", json.dumps(payload).encode("utf-8"))
        return PageResponse(429, "application/json", b"")

    crawler = CategoryCrawler(
        AI_TOOLS_PROFILE,
        RunnerConfig(
            state_path=tmp_path / "search.sqlite",
            max_requests=10,
            max_seconds=60,
            concurrency=1,
            delay=0,
        ),
        fetch=fetch,
    )
    try:
        queued = crawler.search("test-token", max_queries=3)
        assert queued == 1
        # Second call hit 429 and stopped immediately (did not attempt 3rd query).
        assert len(calls) == 2
        assert calls[0][1] == "test-token"
        assert crawler.frontier.search_cursor() == 2
        assert "aistudio.example.org" in {
            item.host for item in crawler.frontier.claim(4, max_pages_domain=1)
        }
    finally:
        crawler.close()

    report_path = tmp_path / "ai-report.sqlite"
    write_category_report(
        report_path,
        candidates=[],
        stats={
            "category": "ai-tools",
            "requests": 2,
            "duration_seconds": 1.0,
            "requests_per_second": 2.0,
            "seed_dir_hosts_queued": 5,
            "candidates": 0,
            "review_eligible": 0,
            "funnel": {
                "attempted_hosts": 1,
                "homepage_checked_hosts": 1,
                "homepage_verified_hosts": 1,
                "content_checked_hosts": 0,
                "content_verified_hosts": 0,
                "sitemap_links_queued": 2,
                "search_leads_queued": 1,
            },
            "outcomes": {"search-http-429": 1},
        },
    )
    md = render_category_report_markdown(report_path)
    assert "## Current-Run Funnel" in md
    assert "| Search Leads Queued | 1 |" in md
    assert "| Sitemap Links Queued | 2 |" in md
    assert "Seed-dir leads queued:** 5" in md
    assert "2.00 req/s" in md
