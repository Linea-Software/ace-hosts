"""Deterministic, conservative verification of public anime and reading pages.

This module accepts already-fetched HTML; it performs no I/O, runs no script,
and exposes only bounded title/category metadata and stable diagnostic codes.
In particular, a topical title or a plausible URL is *not* content evidence.
"""
# pyright: reportImplicitStringConcatenation=false
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import cast
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

from ace_anime_discovery.taxonomy import (
    CATEGORY_PATTERNS,
    CONTENT_TYPES,
    NEWS_SEGMENTS,
    NON_CONTENT_SEGMENTS,
    SHOP_SEGMENTS,
)

MAX_HTML_CHARS = 650_000
MAX_TITLE_CHARS = 200
MAX_JSON_LD_CHARS = 32_000
MAX_LINKS = 250
MAX_IMAGES = 200
MAX_SCANNED_LINKS = 4000
MAX_SCANNED_IMAGES = 4000

_VISUAL = frozenset({"manga", "manhwa", "manhua", "webtoon", "scanlation"})
_NOVELS = frozenset({"light-novel", "webnovel"})
_SUPPORTED = CONTENT_TYPES

_CHAPTER = re.compile(
    r"(?<![a-z])(?:chapters?|chap\.?\s*\d+|ch\.?\s*\d+|episodes?|eps?[-_.\s]?\d+|"
    r"cap[ií]tulos?|epis[oó]dios?|chapitres?|kapitel|folgen?|capitol[oi]|episodio|episodi|"
    r"b[oö]l[uü]m|g[lł]ava|глава|серия|эпизод|розділ|rozdzia[lł]|kapitola|"
    r"bab\s*\d+|bagian\s*\d+|ch[uươ]{1,2}ng\s*\d+|ova[-_.\s]?\d+|"
    r"prologue|epilogue|番外|プロローグ|エピローグ|"
    r"第\s*\d+\s*[話话章回]|第.{1,12}(?:話|话|章|回)|제?\s*\d+\s*[화장편]|"
    r"ตอนที่\s*\d+|ตอน\s*\d+|t[aậ]p\s*\d+|الحلقة|الفصل|章节|章節)(?![a-z])",
    re.I,
)
_SERIES = re.compile(
    r"(?<![a-z])(?:series|serie|série|season|seasons|episodes?|episodi|"
    r"chapters?|cap[ií]tulos?|chapitres?|kapitel|b[oö]l[uü]m|глава|"
    r"ch[uươ]{1,2}ng\s*\d+|bab\s*\d+|volume\s*\d+|vol\.\s*\d+|"
    r"chapter\s+list|episode\s+list|all\s+chapters|目录|目錄|목록|"
    r"作品|連載|연재|章节|章節|全集|ตอนที่|الفصل)(?![a-z])",
    re.I,
)
_NOVEL_CHAPTER = re.compile(
    r"(?<![a-z])(?:novels?|novela|romanzo|romance|ranobe|小説|小说|小說|"
    r"轻小说|輕小說|ラノベ|소설|노벨|นิยาย|truy[eệ]n|tiểu thuyết|"
    r"глава|ранобэ|رواية)(?![a-z])",
    re.I,
)
_READER = re.compile(
    r"(?<![a-z])(?:manga[-_\s]?(?:reader|viewer)|comic[-_\s]?(?:reader|viewer)|"
    r"chapter[-_\s]?(?:reader|viewer|view|images|pages|content)|"
    r"reader[-_\s]?(?:images|pages|container|area|content|wrap(?:per)?)|"
    r"reading[-_\s]?area|webtoon[-_\s]?(?:reader|viewer)|"
    r"novel[-_\s]?(?:body|content)|page[-_\s]?(?:image|img)|reading-content)(?![a-z])",
    re.I,
)
_PLAYER = re.compile(
    r"(?<![a-z])(?:video[-_\s]?player|anime[-_\s]?player|episode[-_\s]?player|"
    r"player[-_\s]?(?:embed|container|box|wrapper|frame|area)|embed[-_\s]?player|"
    r"watch[-_\s]?player|stream[-_\s]?player|video[-_\s]?embed|"
    r"episode[-_\s]?servers?|servers?[-_\s]?list|jwplayer|video-js|plyr|artplayer)(?![a-z])",
    re.I,
)
_NOVEL_BODY = re.compile(
    r"(?:novel|chapter|reading|story|book)[-_\s]?(?:body|content|text|prose)|"
    r"(?:entry-content|reading-area|chapter-inner)",
    re.I,
)
_PAGE_IMAGE = re.compile(
    r"(?:page|chapter|reader|comic|manga)[-_ ]?\d{1,4}\b|(?:page|chapter)[-_ ]?(?:image|img)",
    re.I,
)
_IMAGE_URL_HINT = re.compile(
    r"\.(?:avif|webp|jpe?g|png)(?:[?#]|$)",
    re.I,
)
_HYDRATED_PAGE_KEYS = frozenset({
    "pages", "images", "chapterimages", "pageurls", "chapterpages", "readerimages", "imglist",
})
_MAX_HYDRATED_JSON_CHARS = 96_000
_ANIME_ROUTE_SEGMENTS = frozenset({
    "anime", "animes", "watch", "episode", "episodes", "ep", "stream",
    "ver", "guarda", "assistir", "regarder", "nonton", "izle", "ova", "ona",
})
_VISUAL_NOVEL_ROUTE_SEGMENTS = frozenset({
    "manga", "mangas", "manhwa", "manhua", "webtoon", "webtoons",
    "comic", "comics", "komik", "series", "title", "titles",
    "novel", "novels", "webnovel", "light-novel", "story", "stories",
    "book", "books", "obra", "serie", "werk",
})

_NON_CONTENT_SEGMENTS = NON_CONTENT_SEGMENTS
_NEWS_SEGMENTS = NEWS_SEGMENTS
_SHOP_SEGMENTS = SHOP_SEGMENTS
_ERROR_TITLE = re.compile(
    r"^(?:404|403|not found|access denied|just a moment|error|"
    r"under construction|coming soon)\b",
    re.I,
)
_EDITORIAL_TITLE = re.compile(
    r"(?<![a-z])(?:news|reviews?|recap|interviews?|press release|"
    r"release date|announced|breaking)(?![a-z])",
    re.I,
)
_PRODUCT_ACTION = re.compile(
    r"(?<![a-z])(?:add to cart|buy now|shop now|in stock|"
    r"add to basket|ajouter au panier|comprar ahora|"
    r"aggiungi al carrello|カートに入れる|장바구니)(?![a-z])",
    re.I,
)


@dataclass(frozen=True)
class ContentVerificationResult:
    """Bounded, reproducible verification decision and diagnostic signal codes."""

    verified: bool
    codes: tuple[str, ...]
    title: str
    categories: tuple[str, ...]
    positive_signals: tuple[str, ...]
    negative_signals: tuple[str, ...]


def _clean(text: str, limit: int = MAX_TITLE_CHARS) -> str:
    return " ".join(text.split())[:limit]


def _categories(text: str) -> set[str]:
    return {name for name, pattern in CATEGORY_PATTERNS if pattern.search(text)}


def _schema_types(value: object) -> set[str]:
    """Read only JSON-LD @type, never untrusted names or descriptions."""
    result: set[str] = set()
    stack: list[tuple[object, int]] = [(value, 0)]
    visited = 0
    while stack and visited < 160:
        current, depth = stack.pop()
        visited += 1
        if depth >= 7:
            continue
        if isinstance(current, dict):
            obj = cast(dict[str, object], current)
            raw_type = obj.get("@type")
            types: list[object] = (
                cast(list[object], raw_type) if isinstance(raw_type, list)
                else [raw_type]
            )
            for item in types:
                if isinstance(item, str):
                    result.add(item.rsplit("/", 1)[-1].casefold())
            for child in obj.values():
                if isinstance(child, (dict, list)):
                    stack.append((cast(object, child), depth + 1))
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in cast(list[object], current)[:60])
    return result


def _hydrated_reader_images(value: object) -> int:
    """Count image URLs in bounded SPA hydration JSON arrays under reader keys."""
    found = 0
    stack: list[tuple[object, int]] = [(value, 0)]
    visited = 0
    while stack and visited < 240 and found < MAX_IMAGES:
        current, depth = stack.pop()
        visited += 1
        if depth >= 8:
            continue
        if isinstance(current, dict):
            obj = cast(dict[str, object], current)
            for key, child in obj.items():
                normalized_key = key.casefold().replace("_", "").replace("-", "")
                if normalized_key in _HYDRATED_PAGE_KEYS and isinstance(child, list):
                    for item in cast(list[object], child)[:MAX_IMAGES]:
                        candidate = ""
                        if isinstance(item, str):
                            candidate = item
                        elif isinstance(item, dict):
                            item_dict = cast(dict[str, object], item)
                            for url_key in ("url", "src", "image", "img"):
                                raw = item_dict.get(url_key)
                                if isinstance(raw, str):
                                    candidate = raw
                                    break
                        if candidate and _IMAGE_URL_HINT.search(candidate) and not candidate.startswith(
                            ("data:", "javascript:")
                        ):
                            found += 1
                            if found >= MAX_IMAGES:
                                return found
                elif isinstance(child, (dict, list)):
                    stack.append((cast(object, child), depth + 1))
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in cast(list[object], current)[:40])
    return found


def _first_srcset_url(raw: str) -> str:
    first = raw.split(",", 1)[0].strip()
    return first.split(" ", 1)[0].strip() if first else ""


class _ContentParser:
    """Extract bounded structural observations from one Beautiful Soup tree."""

    def __init__(self, page_url: str) -> None:
        self.page_url: str = page_url
        self.host: str = urlsplit(page_url).hostname or ""
        self.title_parts: list[str] = []
        self.og_title: str = ""
        self.description: str = ""
        self.headings: list[str] = []
        self.body_text_samples: list[str] = []
        self.link_targets: set[str] = set()
        self.reader_images: int = 0
        self.reader_container: bool = False
        self.player_container: bool = False
        self.video_sources: int = 0
        self.iframes: int = 0
        self.novel_chars: int = 0
        self.novel_paragraphs: int = 0
        self.novel_container: bool = False
        self.schema_types: set[str] = set()
        self.hydrated_reader_images: int = 0

    @staticmethod
    def _classes(tag: Tag) -> str:
        raw_classes: object = tag.get("class") or []
        tokens = (
            " ".join(str(token) for token in cast(list[object], raw_classes))
            if isinstance(raw_classes, list) else str(raw_classes)
        )
        return " ".join((tokens, str(tag.get("id") or ""), str(tag.get("itemprop") or "")))

    def feed(self, html: str, *, parsed_soup: BeautifulSoup | None = None) -> None:
        soup = parsed_soup if parsed_soup is not None else BeautifulSoup(html[:MAX_HTML_CHARS], "lxml")
        title = soup.find("title")
        self.title_parts = [title.get_text(" ", strip=True)[:200]] if title else []
        self.headings = [
            _clean(heading.get_text(" ", strip=True), 220)
            for heading in soup.select("h1, h2, h3")[:12]
        ]
        for meta in soup.select("meta"):
            key = str(meta.get("property") or meta.get("name") or "").casefold()
            content = str(meta.get("content") or "")
            if key in {"og:title", "twitter:title"} and not self.og_title:
                self.og_title = _clean(content)
            if key in {"description", "og:description", "twitter:description"} and not self.description:
                self.description = _clean(content, 300)

        for script in soup.select('script[type="application/ld+json"]')[:8]:
            payload_text = script.get_text()[:MAX_JSON_LD_CHARS]
            try:
                self.schema_types.update(_schema_types(cast(object, json.loads(payload_text))))
            except (ValueError, TypeError, RecursionError):
                continue

        next_data = soup.find("script", id="__NEXT_DATA__") or soup.find("script", id="__NUXT_DATA__")
        if next_data is not None:
            raw_next = next_data.get_text()[:_MAX_HYDRATED_JSON_CHARS]
            try:
                self.hydrated_reader_images = _hydrated_reader_images(
                    cast(object, json.loads(raw_next))
                )
            except (ValueError, TypeError, RecursionError):
                self.hydrated_reader_images = 0

        containers = soup.select("div, section, main, article")
        for tag in containers:
            marker = self._classes(tag)
            if not self.reader_container and _READER.search(marker):
                self.reader_container = True
            if not self.novel_container and _NOVEL_BODY.search(marker):
                self.novel_container = True
            if not self.player_container and (
                _PLAYER.search(marker)
                or tag.has_attr("data-embed")
                or tag.has_attr("data-video")
                or tag.has_attr("data-stream")
            ):
                self.player_container = True

        # Cap accepted reader images, not the first decorative images.
        for image in soup.find_all("img", limit=MAX_SCANNED_IMAGES):
            if self.reader_images >= MAX_IMAGES:
                break
            source = (
                image.get("src") or image.get("data-src")
                or image.get("data-original") or image.get("data-lazy-src")
                or image.get("data-img") or image.get("data-url")
                or image.get("data-page-src") or image.get("data-cfsrc")
            )
            url = str(source or "")
            if not url and image.get("srcset"):
                url = _first_srcset_url(str(image.get("srcset") or ""))
            if not url:
                picture = image.find_parent("picture")
                if picture is not None:
                    pic_source = picture.find("source", srcset=True)
                    if pic_source is not None:
                        url = _first_srcset_url(str(pic_source.get("srcset") or ""))
            if not url or url.startswith(("data:", "javascript:")):
                continue
            own = self._classes(image)
            context = any(
                _READER.search(self._classes(parent))
                for parent in image.parents
                if parent.name in {"div", "section", "main", "article"}
            )
            if context or _READER.search(own) or _PAGE_IMAGE.search(
                " ".join((own, str(image.get("alt") or ""), url.rsplit("/", 1)[-1]))
            ):
                self.reader_images += 1
        if self.hydrated_reader_images > self.reader_images:
            self.reader_images = min(MAX_IMAGES, self.hydrated_reader_images)

        for video in soup.select("video"):
            if video.get("src") or video.has_attr("controls") or video.get("data-src"):
                self.video_sources += 1
        for source in soup.select("source[src]"):
            if str(source.get("type") or "").casefold().startswith("video/"):
                self.video_sources += 1
        for iframe in soup.select("iframe"):
            address = str(iframe.get("src") or iframe.get("data-src") or "")
            if address and not address.startswith(("javascript:", "data:", "#")) and (
                iframe.has_attr("allowfullscreen")
                or "player" in self._classes(iframe).casefold()
                or "embed" in address.casefold()
            ):
                self.iframes += 1

        for link in soup.find_all("a", href=True, limit=MAX_SCANNED_LINKS):
            if len(self.link_targets) >= MAX_LINKS:
                break
            self._record_link(
                str(link.get("href") or ""),
                link.get_text(" ", strip=True)[:300],
            )
        for paragraph in soup.find_all("p", limit=300):
            if paragraph.find_parent(["script", "style", "noscript", "template"]):
                continue
            text = _clean(paragraph.get_text(" ", strip=True), 6000)
            if len(text) >= 50:
                self.novel_paragraphs += 1
                self.novel_chars += len(text)

        body = soup.find("body")
        if body is not None:
            for string in body.descendants:
                if len(self.body_text_samples) >= 30:
                    break
                if not isinstance(string, NavigableString) or string.find_parent(
                    ["script", "style", "noscript", "template"]
                ):
                    continue
                if str(string).strip():
                    self.body_text_samples.append(str(string)[:150])

    def _record_link(self, href: str, label: str) -> None:
        if len(self.link_targets) >= MAX_LINKS:
            return
        if href.startswith(("javascript:", "data:", "#", "mailto:")):
            return
        target = urlsplit(urljoin(self.page_url, href))
        if target.scheme not in {"https", "http"} or target.hostname != self.host:
            return
        this = urlsplit(self.page_url)
        path = unquote(target.path)
        if not _CHAPTER.search(path + " " + label):
            return
        if target.path == this.path and target.query == this.query:
            return
        self.link_targets.add(target.path + "?" + target.query)

    @property
    def title(self) -> str:
        return _clean(
            " ".join(self.title_parts) or self.og_title
            or (self.headings[0] if self.headings else "")
        )


def verify_content_page(
    html: str,
    page_url: str,
    *,
    homepage_categories: tuple[str, ...] = (),
    parsed_soup: BeautifulSoup | None = None,
) -> ContentVerificationResult:
    """Require onsite content semantics, not topical metadata or URL shape.

    The caller supplies a permitted, successfully fetched public HTML page.
    This pure function does not fetch, execute JavaScript, retain HTML or
    expose excerpts in signal codes. Homepage genres may support verification,
    but cannot independently verify a content page.
    """
    parsed_url = urlsplit(page_url)
    if parsed_url.scheme not in {"https", "http"} or not parsed_url.hostname:
        return ContentVerificationResult(False, ("invalid_url",), "", (), (), ("invalid_url",))
    parser = _ContentParser(page_url)
    parser.feed(html[:MAX_HTML_CHARS], parsed_soup=parsed_soup)
    title = parser.title
    prominent = " ".join((title, parser.og_title, parser.description, *parser.headings))
    categories = _categories(prominent) | (set(homepage_categories) & _SUPPORTED)
    # Bare "novel" is useful only when an actual chapter is readable.
    if _NOVEL_CHAPTER.search(prominent) and not categories and parser.novel_chars >= 140:
        categories.add("webnovel")
    # Structural novel container + substantial longform chapter prose can verify
    # a chapter page even when a multi-format site only tags anime/manga globally.
    heading_and_path = " ".join((title, *parser.headings, unquote(parsed_url.path)))
    has_novel_prose_structure = (
        parser.novel_container
        and (
            (parser.novel_paragraphs >= 3 and parser.novel_chars >= 400
             and (_CHAPTER.search(heading_and_path) or _NOVEL_CHAPTER.search(heading_and_path)))
            or (parser.novel_paragraphs >= 2 and parser.novel_chars >= 280
                and bool(_CHAPTER.search(heading_and_path)) and bool(parser.link_targets))
        )
    )
    if has_novel_prose_structure:
        categories.add("webnovel")
    positives: set[str] = set()
    negatives: set[str] = set()
    types = parser.schema_types
    segments = [segment.casefold() for segment in unquote(parsed_url.path).split("/") if segment]
    first = segments[1:] if segments and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", segments[0]) else segments
    query = parse_qs(parsed_url.query.casefold(), keep_blank_values=True)

    if any(segment in _NON_CONTENT_SEGMENTS for segment in first) or {"q", "s", "search", "query"} & query.keys():
        negatives.add("listing_or_search_route")
    if any(segment in _SHOP_SEGMENTS for segment in first) or {"product", "offer"} & types:
        negatives.add("commerce_page")
    if any(segment in _NEWS_SEGMENTS for segment in first) or {"newsarticle", "blogposting"} & types:
        negatives.add("editorial_page")
    if not segments:
        negatives.add("homepage_route")
    if _EDITORIAL_TITLE.search(title):
        negatives.add("editorial_page")
    if not title or _ERROR_TITLE.search(title):
        negatives.add("missing_or_error_title")

    has_video_player = bool(parser.video_sources or parser.iframes or parser.player_container)
    if parser.link_targets:
        positives.add("onsite_chapter_episode_links")
    if parser.reader_images:
        positives.add("reader_images")
    if parser.hydrated_reader_images >= 2:
        positives.add("hydrated_reader_images")
    if has_video_player:
        positives.add("playable_video")
    if parser.novel_chars >= 140 and parser.novel_paragraphs >= 2:
        positives.add("longform_paragraphs")
    if parser.novel_container:
        positives.add("novel_content_container")
    comic_schema = bool(types & {
        "comicstory", "comicseries", "comicissue", "visualartwork", "comic",
    })
    series_schema = bool(types & {
        "creativeworkseries", "bookseries", "comicseries", "tvseries", "tvseason",
    })
    episode_schema = bool(types & {"tvepisode", "episode"})
    if comic_schema or series_schema or episode_schema or types & {"chapter", "book"}:
        positives.add("content_schema")
    if _PRODUCT_ACTION.search(" ".join(parser.body_text_samples)):
        negatives.add("commercial_action")
    if not categories:
        negatives.add("no_supported_genre")
    if not parser.link_targets and not parser.reader_images and not (
        has_video_player or parser.novel_chars >= 140
    ):
        negatives.add("no_content_structure")

    heading_text = " ".join((title, *parser.headings))
    path_text = unquote(parsed_url.path)
    chapter_context = bool(_CHAPTER.search(heading_text + " " + path_text))
    novel_context = bool(_NOVEL_CHAPTER.search(heading_text + " " + path_text))
    series_context = bool(_SERIES.search(heading_text + " " + path_text))
    anime_route = bool(first and first[0] in _ANIME_ROUTE_SEGMENTS and len(first) >= 2)
    visual_novel_route = bool(
        first and first[0] in _VISUAL_NOVEL_ROUTE_SEGMENTS and len(first) >= 2
    )
    count_links = len(parser.link_targets)
    content_code = ""
    if categories & _VISUAL and (
        (parser.reader_images >= 2 and
         (parser.reader_container or chapter_context or comic_schema or count_links > 0))
        or (parser.reader_images >= 1 and chapter_context and count_links >= 1)
    ):
        content_code = "verified_reader"
    elif "anime" in categories and has_video_player and (
        chapter_context or episode_schema or count_links >= 1
    ):
        content_code = "verified_episode"
    elif categories & _NOVELS and parser.novel_paragraphs >= 2 and parser.novel_chars >= 140 and (
        chapter_context or novel_context or (parser.novel_container and count_links >= 1)
        or "chapter" in types
    ):
        content_code = "verified_novel_chapter"
    elif (categories & (_VISUAL | _NOVELS)) and (
        (count_links >= 2 and (series_context or chapter_context or comic_schema or series_schema))
        or (count_links >= 3 and visual_novel_route)
        or (count_links >= 1 and series_schema and series_context)
    ):
        content_code = "verified_series_chapters"
    elif "anime" in categories and (
        (count_links >= 2 and (series_context or chapter_context or series_schema or anime_route))
        or (count_links >= 1 and series_schema and (series_context or chapter_context))
    ):
        content_code = "verified_series_chapters"

    hard_veto = negatives & {
        "listing_or_search_route", "commerce_page", "editorial_page",
        "homepage_route", "missing_or_error_title", "no_supported_genre",
    }
    if "commercial_action" in negatives and (
        "commerce_page" in negatives or "product" in types
        or bool(_PRODUCT_ACTION.search(title))
        or any(_PRODUCT_ACTION.search(heading) for heading in parser.headings)
    ):
        hard_veto.add("commerce_page")
    verified = bool(content_code) and not hard_veto
    insufficient_codes: list[str] = []
    if not content_code:
        negatives.add("insufficient_content_evidence")
        insufficient_codes.append("insufficient_content_evidence")
        if not positives:
            insufficient_codes.append("missing_media_or_reader")
        else:
            if (
                parser.novel_container
                and parser.novel_paragraphs >= 2
                and parser.novel_chars >= 140
                and not (chapter_context or novel_context or count_links >= 1 or "chapter" in types)
            ):
                insufficient_codes.append("missing_chapter_context")
                if not (categories & _NOVELS):
                    insufficient_codes.append("missing_novel_category")
            elif has_video_player and not (chapter_context or episode_schema or count_links >= 1):
                insufficient_codes.append("missing_chapter_context")
            elif parser.reader_images >= 1 and not (
                (parser.reader_images >= 2 and (parser.reader_container or chapter_context or comic_schema or count_links > 0))
                or (parser.reader_images >= 1 and chapter_context and count_links >= 1)
            ):
                insufficient_codes.append(
                    "missing_chapter_context" if parser.reader_images >= 2 else "missing_second_signal"
                )
            elif count_links >= 1 and not (parser.reader_images or has_video_player or parser.novel_container):
                insufficient_codes.append(
                    "missing_second_signal" if count_links == 1 else "missing_media_or_reader"
                )
            elif len(positives) == 1:
                insufficient_codes.append("missing_second_signal")
            elif not (chapter_context or novel_context or series_context):
                insufficient_codes.append("missing_chapter_context")
            else:
                insufficient_codes.append("missing_media_or_reader")
        for diag_code in insufficient_codes[1:]:
            negatives.add(diag_code)
    codes = (
        (content_code,) if verified
        else tuple(sorted(hard_veto)) or tuple(sorted(set(insufficient_codes)))
    )
    return ContentVerificationResult(
        verified=verified,
        codes=codes,
        title=title,
        categories=tuple(sorted(categories)),
        positive_signals=tuple(sorted(positives)),
        negative_signals=tuple(sorted(negatives)),
    )
