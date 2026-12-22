"""Offline unit tests for ace-discovery-core primitives and category reports."""
from __future__ import annotations

import http.client
import re
import socket
import sqlite3
import ssl
from pathlib import Path
from typing import cast

import pytest

from ace_category_crawlers.report import (
    render_category_report_markdown,
    write_category_report,
)
from ace_discovery_core.frontier import CategoryFrontier, FrontierItem, _retry_delay  # pyright: ignore[reportPrivateUsage]
from ace_discovery_core.html_helpers import parse_html, rank_profile_links
from ace_discovery_core.net import PageResponse, PinnedHttpClient, RequestBudget
from ace_discovery_core.profile import CandidateRecord
from ace_discovery_core.robots import RobotsCache


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"<html>ok</html>",
        version: int = 11,
        will_close: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status: int = status
        self._body: bytes = body
        self.version: int = version
        self.will_close: bool = will_close
        self.headers: dict[str, str] = {"content-type": "text/html", **(headers or {})}

    def read(self, _limit: int = -1) -> bytes:
        return self._body


class _FakeConn:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"<html>ok</html>",
        fail_on_request: Exception | None = None,
    ) -> None:
        self._response: _FakeResponse = _FakeResponse(status=status, body=body)
        self._fail_on_request: Exception | None = fail_on_request
        self.timeout: float = 5.0
        self.close_count: int = 0

    def request(self, _method: str, _target: str, *, headers: dict[str, str]) -> None:
        del headers
        if self._fail_on_request is not None:
            raise self._fail_on_request

    def getresponse(self) -> _FakeResponse:
        return self._response

    def close(self) -> None:
        self.close_count += 1


def test_pinned_http_client_keep_alive_reuse_and_idle_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakeConn] = []

    def make_conn(
        host: str,
        ip: str,
        timeout: float,
        context: ssl.SSLContext,
    ) -> _FakeConn:
        del host, ip, timeout, context
        conn = _FakeConn()
        created.append(conn)
        return conn

    monkeypatch.setattr("ace_discovery_core.net._new_pinned_connection", make_conn)
    resolver_calls: list[str] = []

    def resolve(host: str) -> tuple[str, ...]:
        resolver_calls.append(host)
        return ("93.184.216.34",)

    client = PinnedHttpClient(dns_ttl=60.0, max_idle_connections=2, resolver=resolve)
    budget = RequestBudget(10, 60.0)
    try:
        # Second request to the same host reuses both DNS cache and keep-alive conn.
        client.get("https://a.example.org/1", budget)
        client.get("https://a.example.org/2", budget)
        assert len(created) == 1
        assert resolver_calls == ["a.example.org"]

        # Checking in a third distinct host evicts the oldest idle connection.
        client.get("https://b.example.org/1", budget)
        client.get("https://c.example.org/1", budget)
        assert len(created) == 3
        assert created[0].close_count == 1
    finally:
        client.close()
    assert created[1].close_count == 1
    assert created[2].close_count == 1


def test_pinned_http_client_rejects_unsafe_url_and_retries_dropped_keep_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PinnedHttpClient(resolver=lambda _h: ("93.184.216.34",))
    budget = RequestBudget(5, 60.0)
    with pytest.raises(ValueError):
        client.get("http://insecure.example.org/", budget)

    stale = _FakeConn(fail_on_request=http.client.RemoteDisconnected("closed"))
    fresh = _FakeConn(body=b"<html>recovered</html>")

    def next_conn(
        _host: str,
        _ip: str,
        _timeout: float,
        _ctx: ssl.SSLContext,
    ) -> _FakeConn:
        return fresh

    monkeypatch.setattr("ace_discovery_core.net._new_pinned_connection", next_conn)
    # Put stale connection directly in pool to simulate idle server close.
    stale_http = cast(http.client.HTTPSConnection, cast(object, stale))
    client._checkin("retry.example.org", "93.184.216.34", stale_http)  # pyright: ignore[reportPrivateUsage]
    resp = client.get("https://retry.example.org/2", budget)
    assert resp.body == b"<html>recovered</html>"
    assert stale.close_count >= 1
    client.close()


def test_robots_cache_redirects_pacing_missing_and_failures() -> None:
    delays: dict[str, float] = {}
    cache = RobotsCache(
        default_delay=0.5,
        max_seconds=30.0,
        on_delay=lambda host, delay: delays.__setitem__(host, delay),
    )
    responses: dict[str, PageResponse | Exception] = {
        "https://ok.example.org/robots.txt": PageResponse(
            200, "text/plain", b"User-agent: *\nCrawl-delay: 2\nDisallow: /secret\nAllow: /\n",
        ),
        "https://missing.example.org/robots.txt": PageResponse(
            200, "text/html", b"<html><head><title>404 Not Found</title></head></html>",
        ),
        "https://denied.example.org/robots.txt": PageResponse(403, "text/plain", b""),
        "https://html.example.org/robots.txt": PageResponse(
            200, "text/html", b"<html><title>Challenge</title></html>",
        ),
        "https://redir.example.org/robots.txt": PageResponse(
            301, "text/plain", b"", location="/alt/robots.txt",
        ),
        "https://redir.example.org/alt/robots.txt": PageResponse(
            200, "text/plain", b"User-agent: *\nAllow: /\n",
        ),
        "https://cross.example.org/robots.txt": PageResponse(
            302, "text/plain", b"", location="https://www.cross.example.org/robots.txt",
        ),
        "https://dns.example.org/robots.txt": socket.gaierror("NXDOMAIN"),
        "https://tls.example.org/robots.txt": ssl.SSLError("bad cert"),
        "https://slow.example.org/robots.txt": PageResponse(
            200, "text/plain", b"User-agent: *\nCrawl-delay: 999\nAllow: /\n",
        ),
    }
    calls: list[str] = []

    def req(url: str, *, max_bytes: int = 0) -> PageResponse:
        del max_bytes
        calls.append(url)
        item = responses[url]
        if isinstance(item, Exception):
            raise item
        return item

    assert cache.allowed("https://ok.example.org/page", req)
    assert not cache.allowed("https://ok.example.org/secret", req)
    assert delays["ok.example.org"] == 2.0

    assert cache.allowed("https://missing.example.org/page", req)
    assert "missing.example.org" in cache.missing

    assert not cache.allowed("https://denied.example.org/", req)
    assert not cache.allowed("https://denied.example.org/other", req)
    assert cache.failures["denied.example.org"] == "robots-access-denied"
    assert calls.count("https://denied.example.org/robots.txt") == 1

    assert not cache.allowed("https://html.example.org/", req)
    assert cache.failures["html.example.org"] == "robots-invalid-content"

    assert cache.allowed("https://redir.example.org/watch/1", req)
    assert not cache.allowed("https://cross.example.org/", req)
    assert cache.redirects["cross.example.org"] == "https://www.cross.example.org/"

    assert not cache.allowed("https://dns.example.org/", req)
    assert cache.failures["dns.example.org"] == "robots-dns-error"
    assert not cache.allowed("https://tls.example.org/", req)
    assert cache.failures["tls.example.org"] == "robots-tls-error"
    assert not cache.allowed("https://slow.example.org/", req)
    assert cache.failures["slow.example.org"] == "robots-pacing-exceeds-budget"


def test_category_frontier_backoff_interleaving_and_eligibility(tmp_path: Path) -> None:
    assert _retry_delay("", 1) == 30 * 86400
    assert _retry_delay("robots-access-denied", 1) == 30 * 86400
    assert _retry_delay("robots-dns-error", 0) == 7 * 86400
    assert _retry_delay("robots-dns-error", 2) == 28 * 86400
    assert _retry_delay("http-503", 0) == 86400
    assert _retry_delay("http-503", 3) == 8 * 86400

    frontier = CategoryFrontier(tmp_path / "cat.sqlite", category="streaming")
    try:
        frontier.register_skip_hosts({"blocked.example.org"})
        assert not frontier.add("https://blocked.example.org/", depth=0, source="seed")
        assert frontier.add("https://a.example.org/", depth=0, source="seed", priority=60)
        assert frontier.add("https://a.example.org/watch/1", depth=1, source="internal", priority=50)
        assert frontier.add("https://b.example.org/", depth=0, source="seed", priority=60)

        first_batch = frontier.claim(3, max_pages_domain=2)
        assert {item.host for item in first_batch} == {"a.example.org", "b.example.org"}
        assert len(first_batch) == 2

        # budget-exhausted returns item to pending without penalty.
        a_item = next(item for item in first_batch if item.host == "a.example.org")
        frontier.complete(a_item, "budget-exhausted")
        row = cast(
            tuple[str, int],
            frontier.conn.execute("SELECT status, attempts FROM frontier WHERE url=?", (a_item.url,)).fetchone(),
        )
        assert row == ("pending", 0)

        frontier.record_evidence(
            host="a.example.org",
            url="https://a.example.org/",
            kind="homepage",
            title="StreamBox Home",
            reason="ok",
            signals=("homepage_streaming_topic",),
        )
        frontier.record_evidence(
            host="a.example.org",
            url="https://a.example.org/watch/1",
            kind="content",
            title="First Movie Title",
            reason="ok",
            signals=("playable_media",),
        )
        frontier.record_evidence(
            host="a.example.org",
            url="https://a.example.org/watch/2",
            kind="content",
            title="Second Movie Title",
            reason="ok",
            signals=("playable_media",),
        )
        assert frontier.homepage_verified("a.example.org")
        candidates = frontier.candidates()
        assert len(candidates) == 1
        assert candidates[0].review_eligible
        assert isinstance(FrontierItem("https://x.example.org/", "x.example.org", 0, "seed", "lead"), FrontierItem)
    finally:
        frontier.close()


def test_rank_profile_links_prioritizes_content_and_filters_noise() -> None:
    html = (
        "<html><head><title>Hub</title></head><body>"
        + '<a href="/watch/horizon">Watch Horizon</a>'
        + '<a href="/watch/horizon?ref=dup">Watch Horizon Dup</a>'
        + '<a href="/login">Sign in</a>'
        + '<a href="/tag/movies">Movies Tag</a>'
        + '<a href="/about-stream">Watch online info</a>'
        + '<a href="https://github.com/org/repo">Stream repo</a>'
        + '<a href="https://newstream.example.org/">Watch live tv</a>'
        + "".join(f'<a href="https://gen{i}.example.org/">Link {i}</a>' for i in range(8))
        + "</body></html>"
    )
    parsed = parse_html(html)
    links = rank_profile_links(
        parsed,
        "https://hub.example.org/",
        is_topical_text=re.compile(r"watch|stream", re.IGNORECASE),
        is_content_path=re.compile(r"^/watch/[^/?#]+", re.IGNORECASE),
        allow_generic_external=True,
        limit=20,
    )
    assert links[0] == "https://newstream.example.org/"
    assert "https://hub.example.org/watch/horizon" in links
    assert "https://hub.example.org/watch/horizon?ref=dup" not in links
    assert "https://hub.example.org/login" not in links
    assert "https://hub.example.org/tag/movies" not in links
    assert "https://github.com/org/repo" not in links
    generic_count = sum(1 for url in links if url.startswith("https://gen"))
    assert generic_count == 5


def test_category_report_sqlite_and_markdown_summary(tmp_path: Path) -> None:
    report_path = tmp_path / "crawl-report.sqlite"
    candidates = [
        CandidateRecord(
            hostname="streambox.example.org",
            category="streaming",
            review_eligible=True,
            homepage_verified=True,
            verified_pages=3,
            distinct_titles=3,
            reason="verified_homepage_and_two_pages",
            evidence_urls=("https://streambox.example.org/watch/secret?token=abc",),
            signals=("playable_media", "homepage_streaming_topic"),
        ),
        CandidateRecord(
            hostname="partial.example.org",
            category="streaming",
            review_eligible=False,
            homepage_verified=False,
            verified_pages=1,
            distinct_titles=1,
            reason="missing_verified_homepage",
            evidence_urls=("https://partial.example.org/watch/one",),
            signals=("playable_media",),
        ),
    ]
    stats: dict[str, object] = {
        "category": "streaming",
        "requests": 12,
        "duration_seconds": 3.45,
        "candidates": 2,
        "review_eligible": 1,
        "outcomes": {"content_verified": 4, "homepage_verified": 1, "robots-dns-error": 2},
    }
    write_category_report(report_path, candidates=candidates, stats=stats)
    assert report_path.is_file()
    assert b"token=abc" not in report_path.read_bytes()
    with sqlite3.connect(report_path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM candidates WHERE review_eligible=1").fetchone()[0] == 1
        assert db.execute("SELECT count FROM outcomes WHERE outcome='robots-dns-error'").fetchone()[0] == 2

    md = render_category_report_markdown(report_path)
    assert "# streaming Discovery Report" in md
    assert "streambox.example.org" in md
    assert "partial.example.org" in md
    assert "robots-dns-error" in md


class _StreamFakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        version: int = 11,
        will_close: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status: int = status
        self._body: bytes = body
        self._offset: int = 0
        self.version: int = version
        self.will_close: bool = will_close
        self.headers: dict[str, str] = {"content-type": "text/html", **(headers or {})}

    def read(self, amt: int = -1) -> bytes:
        if self._offset >= len(self._body):
            return b""
        if amt < 0:
            chunk = self._body[self._offset:]
            self._offset = len(self._body)
            return chunk
        chunk = self._body[self._offset:self._offset + amt]
        self._offset += len(chunk)
        return chunk


def test_pinned_http_client_gzip_decompression_and_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gzip

    raw = b"<html><title>Compressed</title>" + (b"anime " * 500) + b"</html>"
    compressed = gzip.compress(raw)
    seen_headers: list[dict[str, str]] = []

    class _GzipConn:
        def __init__(self) -> None:
            self.timeout: float = 5.0
            self.close_count: int = 0

        def request(self, _method: str, _target: str, *, headers: dict[str, str]) -> None:
            seen_headers.append(dict(headers))

        def getresponse(self) -> _StreamFakeResponse:
            return _StreamFakeResponse(
                body=compressed,
                headers={
                    "content-type": "text/html; charset=utf-8",
                    "content-encoding": "gzip",
                    "content-length": str(len(compressed)),
                },
            )

        def close(self) -> None:
            self.close_count += 1

    def make_gzip_conn(
        _host: str,
        _ip: str,
        _timeout: float,
        _context: ssl.SSLContext,
    ) -> _GzipConn:
        return _GzipConn()

    monkeypatch.setattr("ace_discovery_core.net._new_pinned_connection", make_gzip_conn)
    client = PinnedHttpClient(resolver=lambda _h: ("93.184.216.34",))
    try:
        resp = client.get("https://gzip.example.org/", RequestBudget(5, 60.0), max_bytes=10_000)
        assert resp.body == raw
        assert seen_headers[0]["Accept-Encoding"] == "gzip"
    finally:
        client.close()


def test_gzip_zip_bomb_capped_and_invalid_gzip_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gzip

    bomb = gzip.compress(b"A" * 200_000)
    assert len(bomb) < 1000
    created: list[object] = []

    def make_conn(body: bytes, content_type: str = "text/html", encoding: str = "gzip") -> object:
        class _Conn:
            def __init__(self) -> None:
                self.timeout: float = 5.0
                self.close_count: int = 0

            def request(self, _method: str, _target: str, *, headers: dict[str, str]) -> None:
                del headers

            def getresponse(self) -> _StreamFakeResponse:
                return _StreamFakeResponse(
                    body=body,
                    headers={"content-type": content_type, "content-encoding": encoding},
                )

            def close(self) -> None:
                self.close_count += 1

        conn = _Conn()
        created.append(conn)
        return conn

    def make_bomb_conn(
        _host: str,
        _ip: str,
        _timeout: float,
        _context: ssl.SSLContext,
    ) -> object:
        return make_conn(bomb)

    def make_bad_conn(
        _host: str,
        _ip: str,
        _timeout: float,
        _context: ssl.SSLContext,
    ) -> object:
        return make_conn(b"not-valid-gzip")

    client = PinnedHttpClient(resolver=lambda _h: ("93.184.216.34",))
    try:
        monkeypatch.setattr("ace_discovery_core.net._new_pinned_connection", make_bomb_conn)
        with pytest.raises(ValueError, match="byte limit"):
            client.get("https://bomb.example.org/", RequestBudget(5, 60.0), max_bytes=2048, truncate=False)

        resp = client.get("https://bomb.example.org/html", RequestBudget(5, 60.0), max_bytes=2048, truncate=True)
        assert len(resp.body) == 2048
        # Truncated keep-alive connection must be closed, never reused.
        assert getattr(created[-1], "close_count") == 1

        monkeypatch.setattr("ace_discovery_core.net._new_pinned_connection", make_bad_conn)
        with pytest.raises(ValueError, match="invalid gzip"):
            client.get("https://bad.example.org/", RequestBudget(5, 60.0), max_bytes=2048, truncate=True)
    finally:
        client.close()


def test_html_truncation_vs_strict_rejection_for_robots_and_json() -> None:
    from ace_discovery_core.net import _read_response_body  # pyright: ignore[reportPrivateUsage]

    oversized_html = b"<html><title>Big</title>" + (b"x" * 2000) + b"</html>"
    html_resp = _StreamFakeResponse(body=oversized_html)
    body, truncated = _read_response_body(
        html_resp,
        content_type="text/html",
        content_encoding="",
        content_length=str(len(oversized_html)),
        max_bytes=512,
        truncate=True,
    )
    assert truncated is True
    assert body == oversized_html[:512]

    strict_html = _StreamFakeResponse(body=oversized_html)
    with pytest.raises(ValueError, match="too large"):
        _read_response_body(
            strict_html,
            content_type="text/html",
            content_encoding="",
            content_length=str(len(oversized_html)),
            max_bytes=512,
            truncate=False,
        )

    # Non-HTML endpoints (robots.txt / JSON APIs) remain strictly rejected even if truncate=True.
    json_resp = _StreamFakeResponse(body=b'{"items": "' + (b"a" * 2000) + b'"}')
    with pytest.raises(ValueError, match="byte limit"):
        _read_response_body(
            json_resp,
            content_type="application/json",
            content_encoding="",
            content_length="",
            max_bytes=512,
            truncate=True,
        )

    robots_resp = _StreamFakeResponse(body=b"User-agent: *\n" + (b"Disallow: /a\n" * 200))
    with pytest.raises(ValueError, match="byte limit"):
        _read_response_body(
            robots_resp,
            content_type="text/plain",
            content_encoding="",
            content_length="",
            max_bytes=512,
            truncate=False,
        )


def test_robots_cache_load_store_ttl_and_crawl_delay_persistence() -> None:
    from ace_discovery_core.robots import (
        ROBOTS_POLICY_TTL_SECONDS,
        ROBOTS_TEMP_ERROR_TTL_SECONDS,
        RobotsCacheEntry,
    )

    clock = [1000.0]
    stored: dict[str, RobotsCacheEntry] = {}

    def req_ok(url: str, *, max_bytes: int = 0) -> PageResponse:
        del max_bytes
        if "slow.example.org" in url:
            return PageResponse(
                200, "text/plain",
                b"User-agent: *\nCrawl-delay: 5\nDisallow: /private\nAllow: /\n",
            )
        if "missing.example.org" in url:
            return PageResponse(404, "text/plain", b"")
        if "denied.example.org" in url:
            return PageResponse(403, "text/plain", b"")
        if "temp.example.org" in url:
            return PageResponse(503, "text/plain", b"")
        raise AssertionError(f"unexpected robots fetch: {url}")

    first = RobotsCache(
        default_delay=0.5,
        max_seconds=30.0,
        store_entry=lambda entry: stored.__setitem__(entry.host, entry),
        now_fn=lambda: clock[0],
    )
    assert first.allowed("https://slow.example.org/watch/1", req_ok)
    assert not first.allowed("https://slow.example.org/private/1", req_ok)
    assert first.allowed("https://missing.example.org/a", req_ok)
    assert not first.allowed("https://denied.example.org/a", req_ok)
    assert not first.allowed("https://temp.example.org/a", req_ok)
    assert stored["slow.example.org"].expires_at == 1000.0 + ROBOTS_POLICY_TTL_SECONDS
    assert stored["slow.example.org"].delay == 5.0
    assert stored["missing.example.org"].expires_at == 1000.0 + ROBOTS_POLICY_TTL_SECONDS
    assert stored["denied.example.org"].expires_at == 1000.0 + ROBOTS_POLICY_TTL_SECONDS
    assert stored["temp.example.org"].expires_at == 1000.0 + ROBOTS_TEMP_ERROR_TTL_SECONDS

    # Advance 2 hours: all entries are cache hits, disallow/denial and crawl-delay preserved.
    clock[0] += 2 * 3600.0
    delays: dict[str, float] = {}

    def fail_if_fetched(url: str, *, max_bytes: int = 0) -> PageResponse:
        del max_bytes
        raise AssertionError(f"should hit robots cache: {url}")

    second = RobotsCache(
        default_delay=0.5,
        max_seconds=30.0,
        on_delay=lambda host, delay: delays.__setitem__(host, delay),
        initial_entries=list(stored.values()),
        now_fn=lambda: clock[0],
    )
    assert second.allowed("https://slow.example.org/watch/1", fail_if_fetched)
    assert not second.allowed("https://slow.example.org/private/1", fail_if_fetched)
    assert delays["slow.example.org"] == 5.0
    assert second.allowed("https://missing.example.org/a", fail_if_fetched)
    assert not second.allowed("https://denied.example.org/a", fail_if_fetched)
    assert not second.allowed("https://temp.example.org/a", fail_if_fetched)

    # Advance 2 days: temp error expires and is refetched; 7-day policy entries still hit.
    clock[0] += 2 * 86400.0
    refetched: list[str] = []

    def req_temp_only(url: str, *, max_bytes: int = 0) -> PageResponse:
        del max_bytes
        refetched.append(url)
        return PageResponse(404, "text/plain", b"")

    third = RobotsCache(
        default_delay=0.5,
        max_seconds=30.0,
        initial_entries=list(stored.values()),
        now_fn=lambda: clock[0],
    )
    assert third.allowed("https://slow.example.org/watch/1", req_temp_only)
    assert third.allowed("https://temp.example.org/a", req_temp_only)
    assert refetched == ["https://temp.example.org/robots.txt"]
