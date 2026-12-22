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
