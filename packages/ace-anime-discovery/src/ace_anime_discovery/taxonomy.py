"""Canonical domain normalization, genre taxonomy and evidence types.

Single source of truth shared across catalog adapters, HTML extraction,
content verification, frontier storage and candidate classification.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote

from ace_discovery_core.domain import (
    NEWS_SEGMENTS,
    NON_CONTENT_SEGMENTS,
    SEARCH_QUERY_KEYS,
    SHARED_SUFFIXES,
    SHOP_SEGMENTS,
    SKIP_INTERNAL_SEGMENTS,
    SUPPORTED_LANGUAGES,
    is_shared,
    normalize_hostname,
    normalize_languages,
    safe_hostname,
)

CONTENT_TYPES = frozenset({
    "anime", "manga", "manhwa", "manhua", "webtoon", "light-novel",
    "webnovel", "scanlation",
})

# Reject embedded substrings (e.g. Bucaramanga, Mangaluru, animation).
CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anime", re.compile(
        r"(?<![a-z])animes?(?![a-z])|アニメ|动漫|動畫|애니메이션|애니|аниме|أنمي|انمي|อนิเมะ",
        re.IGNORECASE,
    )),
    ("manga", re.compile(
        r"(?<![a-z])mangas?(?![a-z])|漫画|漫畫|マンガ|(?<![a-z])mangá(?![a-z])|"
        + r"манга|مانجا|مانغا|(?<![a-z])komik(?![a-z])|truyện tranh|มังงะ|fumetti giapponesi",
        re.IGNORECASE,
    )),
    ("manhwa", re.compile(r"(?<![a-z])manhwa(?![a-z])|만화|манхва", re.IGNORECASE)),
    ("manhua", re.compile(r"(?<![a-z])manhua(?![a-z])|国漫|國漫", re.IGNORECASE)),
    ("webtoon", re.compile(r"(?<![a-z])webtoons?(?![a-z])|웹툰|条漫|條漫", re.IGNORECASE)),
    ("scanlation", re.compile(
        r"(?<![a-z])scanlations?(?![a-z])|(?<![a-z])scantrad(?![a-z])|(?<![a-z])scanlationes(?![a-z])",
        re.IGNORECASE,
    )),
    ("light-novel", re.compile(
        r"(?<![a-z])light[\s_-]*novels?(?![a-z])|ライトノベル|ラノベ|ранобэ|라이트노벨",
        re.IGNORECASE,
    )),
    ("webnovel", re.compile(
        r"(?<![a-z])web[\s_-]*novels?(?![a-z])|网络小说|網絡小說|웹소설|tiểu thuyết mạng",
        re.IGNORECASE,
    )),
)

# Shared infrastructure rules live in ace_discovery_core.domain.

CONTENT_PAGE_PATH = re.compile(
    r"^/(?:"
    + r"(?:en|it|ja|ko|zh|id|vi|th|es|pt|fr|de|ru|tr|ar)(?:-[a-z]{2,4})?/)?"
    + r"(?:anime|animes|manga|manhwa|manhua|webtoon|webcomic|comic|comics|"
    + r"chapter|chapters|episode|episodes|ep|series|title|titles|read|watch|"
    + r"stream|play|ver|guarda|assistir|regarder|nonton|izle|ova|ona|"
    + r"novel|webnovel|light-novel)/[^/?#]+",
    re.IGNORECASE,
)

# Hostname tokens that indicate a strong anime/manga lead when prioritizing
# unverified community lists (never used as verification proof on their own).
_TOPICAL_HOST_HINT = re.compile(
    r"(?:anime|aniwave|anix|aniwatch|gogoani|hianime|zoro|kissanime|9anime|"
    + r"manga|manhwa|manhua|webtoon|komik|scan|scantrad|toons?|novel|ranobe|"
    + r"wuxia|otaku|subbed|dubbed|hentai|doujin|donghua|bangumi)",
    re.IGNORECASE,
)
_FALSE_HOST_SUBSTRING = re.compile(
    r"(?:bucaramanga|mangalore|mangaluru|mangalica|lamanga|gormangator|mangrove)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Evidence:
    hostname: str
    name: str | None
    category: str
    languages: tuple[str, ...]
    repository: str
    extension_id: str | None
    family: str
    field: str
    license: str | None = None
    origin: str | None = None


def site_categories(text: str) -> tuple[str, ...]:
    """Infer only explicitly mentioned content categories from page metadata."""
    return tuple(name for name, pattern in CATEGORY_PATTERNS if pattern.search(text))


def content_page_path(path: str) -> bool:
    """Concrete content route (not merely a /manga section landing page)."""
    return bool(CONTENT_PAGE_PATH.search(unquote(path)))


def has_topical_hostname_hint(host: str) -> bool:
    """Heuristic priority hint for unverified domain lists, never verification."""
    return bool(_TOPICAL_HOST_HINT.search(host)) and not bool(_FALSE_HOST_SUBSTRING.search(host))


__all__ = [
    "CATEGORY_PATTERNS",
    "CONTENT_PAGE_PATH",
    "CONTENT_TYPES",
    "Evidence",
    "NEWS_SEGMENTS",
    "NON_CONTENT_SEGMENTS",
    "SEARCH_QUERY_KEYS",
    "SHARED_SUFFIXES",
    "SHOP_SEGMENTS",
    "SKIP_INTERNAL_SEGMENTS",
    "SUPPORTED_LANGUAGES",
    "content_page_path",
    "has_topical_hostname_hint",
    "is_shared",
    "normalize_hostname",
    "normalize_languages",
    "safe_hostname",
    "site_categories",
]
