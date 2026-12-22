"""Bounded Beautiful Soup 4 HTML helpers shared across category crawlers."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import cast
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

from ace_discovery_core.domain import (
    SEARCH_QUERY_KEYS,
    SKIP_INTERNAL_SEGMENTS,
    is_shared,
)
from ace_discovery_core.net import MAX_HTML, normalize_url
from ace_discovery_core.policy import public_crawl_url

MAX_JSON_LD_CHARS = 32_000
MAX_TITLE_CHARS = 200
MAX_ANCHORS = 3200
MAX_LINKS = 75

ERROR_TITLE_RE = re.compile(
    r"^(?:404|403|not found|access denied|just a moment|error|"
    + r"under construction|coming soon)\b",
    re.IGNORECASE,
)


def clean_text(text: str, limit: int = MAX_TITLE_CHARS) -> str:
    return " ".join(text.split())[:limit]


def tag_markers(tag: Tag) -> str:
    raw_classes: object = tag.get("class") or []
    tokens = (
        " ".join(str(token) for token in cast(list[object], raw_classes))
        if isinstance(raw_classes, list)
        else str(raw_classes)
    )
    return " ".join((tokens, str(tag.get("id") or ""), str(tag.get("itemprop") or "")))


def is_non_content_internal_url(url: str) -> bool:
    parsed = urlsplit(url)
    segments = [seg.casefold() for seg in unquote(parsed.path).split("/") if seg]
    if segments and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", segments[0]):
        segments = segments[1:]
    if any(seg in SKIP_INTERNAL_SEGMENTS for seg in segments):
        return True
    if parsed.query:
        query = parse_qs(parsed.query.casefold(), keep_blank_values=True)
        if SEARCH_QUERY_KEYS & query.keys():
            return True
    return False


def strip_locale_segment(path: str) -> list[str]:
    segments = [segment.casefold() for segment in unquote(path).split("/") if segment]
    if segments and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", segments[0]):
        return segments[1:]
    return segments


def extract_schema_types(soup: BeautifulSoup) -> set[str]:
    """Read only JSON-LD @type tokens from bounded inline scripts."""
    result: set[str] = set()
    for script in soup.select('script[type="application/ld+json"]')[:8]:
        payload_text = script.get_text()[:MAX_JSON_LD_CHARS]
        try:
            value = cast(object, json.loads(payload_text))
        except (ValueError, TypeError, RecursionError):
            continue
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
                    cast(list[object], raw_type) if isinstance(raw_type, list) else [raw_type]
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


@dataclass(frozen=True)
class ParsedHtml:
    soup: BeautifulSoup
    title: str
    og_title: str
    og_type: str
    description: str
    rating: str
    language: str
    headings: tuple[str, ...]
    schema_types: frozenset[str]
    visible_samples: tuple[str, ...]
    anchors: tuple[tuple[str, str], ...]

    @property
    def prominent_text(self) -> str:
        return " ".join((self.title, self.og_title, self.description, *self.headings))[:6000]


def parse_html(html: str, *, max_chars: int = MAX_HTML) -> ParsedHtml:
    """Parse bounded HTML once and extract common metadata and anchors."""
    soup = BeautifulSoup(html[:max_chars], "lxml")
    title_tag = soup.find("title")
    title = clean_text(title_tag.get_text(" ", strip=True), 200) if title_tag else ""
    root = soup.find("html")
    language = str(root.get("lang") or "")[:100] if root else ""
    headings = tuple(
        clean_text(heading.get_text(" ", strip=True), 220)
        for heading in soup.select("h1, h2, h3")[:15]
    )
    og_title = ""
    og_type = ""
    description = ""
    rating = ""
    for meta in soup.select("meta"):
        key = str(meta.get("property") or meta.get("name") or "").casefold()
        content = clean_text(str(meta.get("content") or ""), 300)
        if key in {"og:title", "twitter:title"} and not og_title:
            og_title = content
        elif key == "og:type" and not og_type:
            og_type = content.casefold()
        elif key in {"description", "og:description", "twitter:description"} and not description:
            description = content
        elif key == "rating" and not rating:
            rating = content.casefold()
    samples: list[str] = []
    body = soup.find("body")
    if body is not None:
        for node in body.descendants:
            if len(samples) >= 40:
                break
            if not isinstance(node, NavigableString) or node.find_parent(
                ["script", "style", "noscript", "template"]
            ):
                continue
            text = str(node).strip()
            if text:
                samples.append(text[:160])
    anchors = tuple(
        (str(link.get("href") or "")[:2048], clean_text(link.get_text(" ", strip=True), 200))
        for link in soup.find_all("a", href=True, limit=MAX_ANCHORS)
    )
    if not title:
        title = og_title or (headings[0] if headings else "")
    return ParsedHtml(
        soup=soup,
        title=title,
        og_title=og_title,
        og_type=og_type,
        description=description,
        rating=rating,
        language=language,
        headings=headings,
        schema_types=frozenset(extract_schema_types(soup)),
        visible_samples=tuple(samples),
        anchors=anchors,
    )


def rank_profile_links(
    parsed: ParsedHtml,
    page_url: str,
    *,
    is_topical_text: re.Pattern[str],
    is_content_path: re.Pattern[str],
    allow_generic_external: bool = False,
    limit: int = MAX_LINKS,
) -> tuple[str, ...]:
    """Rank normalized public HTTPS links using category regexes."""
    if limit <= 0:
        return ()
    host = urlsplit(page_url).hostname
    scores: dict[str, int] = {}
    for href, label in parsed.anchors:
        url = normalize_url(urljoin(page_url, href))
        if not url or not public_crawl_url(url):
            continue
        target = urlsplit(url).hostname
        if target is None or (target != host and is_shared(target)):
            continue
        thematic = bool(is_topical_text.search(unquote(url) + " " + label))
        if target == host:
            if is_non_content_internal_url(url):
                continue
            path = urlsplit(url).path
            if path == "/":
                continue
            if is_content_path.search(unquote(path)):
                score = 55 + (20 if thematic else 0)
            elif thematic:
                score = 45
            else:
                continue
        else:
            if not thematic and not allow_generic_external:
                continue
            score = 80 if thematic else 20
        scores[url] = max(score, scores.get(url, 0))
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    result: list[str] = []
    seen_paths: set[str] = set()
    generic = 0
    for url, score in ranked:
        parsed_url = urlsplit(url)
        if parsed_url.hostname == host:
            if parsed_url.path in seen_paths:
                continue
            seen_paths.add(parsed_url.path)
        if score == 20:
            if generic >= 5:
                continue
            generic += 1
        result.append(url)
        if len(result) >= limit:
            break
    return tuple(result)
