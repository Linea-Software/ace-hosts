"""Bounded Beautiful Soup 4 HTML metadata and link extraction."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
from bs4.element import NavigableString
from typing_extensions import override

from ace_anime_discovery.anime_crawl_policy import public_crawl_url
from ace_anime_discovery.http_client import MAX_HTML, normalize_url
from ace_anime_discovery.taxonomy import content_page_path, is_shared, site_categories

MAX_DIRECTORY_LINKS = 400
MAX_HTML_BYTES = 1_000_000
MAX_LINKS_PER_PAGE = 75
MAX_ANCHORS_PER_PAGE = 3200

OPAQUE_CONTENT_ANCHOR = re.compile(
    r"\b(?:read|watch|stream|chapters?|episodes?|ep\.?\s*\d+|sub|dub|"
    + r"subbed|dubbed|anime|manga|manhwa|manhua|webtoon|novels?|scanlation|"
    + r"capitoli?|episodi|chapitres?|assistir|regarder|nonton|izle)\b|"
    + r"第\s*\d+\s*[話话章回]|الحلقة|ตอนที่|視聴|观看|觀看|보기",
    re.IGNORECASE,
)
# Do not treat access-denied and error pages as content verification.
EMPTY_PAGE_TITLE = re.compile(
    r"^(?:404|403|not found|access denied|just a moment|error|"
    + r"under construction|coming soon)",
    re.IGNORECASE,
)
MISSING_ROBOTS_TITLE = re.compile(
    r"\b(?:404|410)\b|(?:page|file|resource)\s+not\s+found|"
    + r"not\s+found|does\s+not\s+exist",
    re.IGNORECASE,
)

# Skip listing, search, news and shop routes on the same host before enqueueing
# so each site's per-run page quota goes to real series/episode/chapter pages.
_SKIP_INTERNAL_SEGMENTS = frozenset({
    "search", "searches", "category", "categories", "tag", "tags",
    "genre", "genres", "directory", "browse", "archives", "archive",
    "collections", "filter", "filters",
    "news", "blog", "blogs", "article", "articles", "posts", "post",
    "reviews", "review", "interviews", "interview", "press",
    "shop", "store", "product", "products", "merch", "merchandise",
    "cart", "checkout", "collections-shop",
})
_SEARCH_QUERY_KEYS = frozenset({"q", "s", "search", "query"})


def missing_robots_html(body: bytes) -> bool:
    """Recognize only an explicit HTML not-found page, never a challenge."""
    sample = body[:8192].decode("utf-8", "replace")
    title = re.search(
        r"<title(?:\s+[^>]*)?>([^<]{1,200})</title\s*>",
        sample, re.IGNORECASE,
    )
    return bool(title and MISSING_ROBOTS_TITLE.search(title.group(1)))


def is_non_content_internal_url(url: str) -> bool:
    parsed = urlsplit(url)
    segments = [seg.casefold() for seg in unquote(parsed.path).split("/") if seg]
    if segments and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", segments[0]):
        segments = segments[1:]
    if any(seg in _SKIP_INTERNAL_SEGMENTS for seg in segments):
        return True
    if parsed.query:
        query = parse_qs(parsed.query.casefold(), keep_blank_values=True)
        if _SEARCH_QUERY_KEYS & query.keys():
            return True
    return False


_is_non_content_internal_url = is_non_content_internal_url


class DirectoryLinks:
    """One-page directory link extraction using a bounded HTML tree."""

    def __init__(self) -> None:
        self.links: list[str] = []
        self._soup: BeautifulSoup | None = None

    def feed(self, html: str) -> None:
        self._soup = BeautifulSoup(html[:MAX_HTML_BYTES], "lxml")
        self.links = [
            str(link.get("href"))[:2048]
            for link in self._soup.find_all("a", href=True, limit=MAX_DIRECTORY_LINKS)
            if link.get("href")
        ]


class SitePage(DirectoryLinks):
    """Bounded page metadata, without treating SEO/body text as site evidence."""

    def __init__(self) -> None:
        super().__init__()
        self.title_parts: list[str] = []
        self.description: str = ""
        self.keywords: str = ""
        self.og_title: str = ""
        self.language: str = ""
        self.headings: list[str] = []
        self.json_ld: list[str] = []
        self.visible_parts: list[str] = []
        self.canonical: str = ""

    @override
    def feed(self, html: str) -> None:
        super().feed(html)
        soup = self._soup
        if soup is None:
            return
        title = soup.find("title")
        self.title_parts = [title.get_text(" ", strip=True)[:512]] if title else []
        root = soup.find("html")
        self.language = str(root.get("lang") or "")[:100] if root else ""
        self.headings = [
            heading.get_text(" ", strip=True)[:200]
            for heading in soup.select("h1, h2")[:15]
        ]
        self.description = ""
        self.keywords = ""
        self.og_title = ""
        for meta in soup.select("meta"):
            key = str(meta.get("name") or meta.get("property") or "").lower()
            content = str(meta.get("content") or "")[:1000]
            if key in {"description", "og:description", "twitter:description"}:
                if not self.description:
                    self.description = content
            elif key == "keywords":
                self.keywords = content
            elif key in {"og:title", "twitter:title"}:
                self.og_title = content
        self.canonical = ""
        for link in soup.select("link[href][rel]"):
            if "canonical" in str(link.get("rel") or "").casefold():
                self.canonical = str(link.get("href") or "")[:1000]
                break
        self.json_ld = [
            script.get_text()[:1000]
            for script in soup.select('script[type="application/ld+json"]')[:3]
        ]
        self.visible_parts = []
        body = soup.find("body")
        if body is not None:
            for string in body.descendants:
                if len(self.visible_parts) >= 35:
                    break
                if not isinstance(string, NavigableString) or string.find_parent(
                    ["script", "style", "noscript", "template"]
                ):
                    continue
                if cleaned := str(string).strip():
                    self.visible_parts.append(cleaned[:160])

    @property
    def soup(self) -> BeautifulSoup | None:
        return self._soup

    @property
    def title(self) -> str:
        return (" ".join(self.title_parts).strip() or self.og_title)[:200]

    @property
    def visible_text(self) -> str:
        return " ".join(self.visible_parts)[:2500]

    @property
    def topic_text(self) -> str:
        # SEO keyword metadata and incidental body text cannot verify a site.
        return " ".join((
            self.title, self.og_title, self.description, *self.headings,
        ))[:6000]


class LinkCollector:
    """Collect capped anchor targets and visible labels from parsed HTML."""

    def __init__(self) -> None:
        self.links: list[tuple[str, str]] = []

    def feed(self, html: str, *, parsed_soup: BeautifulSoup | None = None) -> None:
        soup = parsed_soup if parsed_soup is not None else BeautifulSoup(html[:MAX_HTML], "lxml")
        self.links = [
            (str(link.get("href") or "")[:2048], link.get_text(" ", strip=True)[:250])
            for link in soup.find_all("a", href=True, limit=MAX_ANCHORS_PER_PAGE)
        ]


def ranked_links(
    html: str,
    page_url: str,
    limit: int = MAX_LINKS_PER_PAGE,
    *,
    allow_generic_external: bool = False,
    allow_opaque_internal: bool = False,
    parsed_soup: BeautifulSoup | None = None,
) -> tuple[str, ...]:
    """Follow topical links; bound generic outbound links to trusted directories."""
    if limit <= 0:
        return ()
    collector = LinkCollector()
    collector.feed(html, parsed_soup=parsed_soup)
    host = urlsplit(page_url).hostname
    scores: dict[str, int] = {}
    for href, label in collector.links:
        url = normalize_url(urljoin(page_url, href))
        if not url or not public_crawl_url(url):
            continue
        target = urlsplit(url).hostname
        if target is None or (target != host and is_shared(target)):
            continue
        thematic = bool(site_categories(unquote(url) + " " + label))
        if target == host:
            if _is_non_content_internal_url(url):
                continue
            path = urlsplit(url).path
            if path == "/":
                continue
            concrete = content_page_path(path)
            recognized = bool(concrete or site_categories(unquote(path)))
            if concrete:
                score = 50 + (25 if thematic else 0)
            elif recognized:
                score = 45 + (25 if thematic else 0)
            elif allow_opaque_internal and OPAQUE_CONTENT_ANCHOR.search(label):
                # Unknown CMS routes are leads, not proof. Allow only a small
                # number per verified topical homepage to limit request cost.
                score = 30
            else:
                continue
        else:
            if not thematic and not allow_generic_external:
                # A random link from an unverified homepage must not trigger
                # a cascade across unrelated sites or SEO link farms.
                continue
            score = 80 if thematic else 20
        scores[url] = max(score, scores.get(url, 0))
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    # Allow only a handful of generic/opaque links, and collapse query variants
    # of the same internal path so multi-page proof hits distinct content URLs.
    result: list[str] = []
    seen_internal_paths: set[str] = set()
    generic = 0
    opaque = 0
    for url, score in ranked:
        parsed = urlsplit(url)
        if parsed.hostname == host:
            if parsed.path in seen_internal_paths:
                continue
            seen_internal_paths.add(parsed.path)
        if score == 30:
            if opaque >= 8:
                continue
            opaque += 1
        if score == 20:
            if generic >= 5:
                continue
            generic += 1
        result.append(url)
        if len(result) >= limit:
            break
    return tuple(result)
