"""Canonical domain normalization, genre taxonomy and evidence types.

Single source of truth shared across catalog adapters, HTML extraction,
content verification, frontier storage and candidate classification.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import cast
from urllib.parse import unquote, urlsplit

from ace_anime_discovery import utils

SUPPORTED_LANGUAGES = frozenset({
    "en", "it", "ja", "ko", "zh", "id", "vi", "th", "es", "pt", "fr",
    "de", "ru", "tr", "ar",
})
CONTENT_TYPES = frozenset({
    "anime", "manga", "manhwa", "manhua", "webtoon", "light-novel",
    "webnovel", "scanlation",
})

NON_CONTENT_SEGMENTS = frozenset({
    "search", "searches", "category", "categories", "tag", "tags",
    "genre", "genres", "directory", "browse", "archives", "archive",
    "collections", "filter", "filters",
})
NEWS_SEGMENTS = frozenset({
    "news", "blog", "blogs", "article", "articles", "posts", "post",
    "reviews", "review", "interviews", "interview", "press",
})
SHOP_SEGMENTS = frozenset({
    "shop", "store", "product", "products", "merch", "merchandise",
    "cart", "checkout", "collections-shop",
})
SEARCH_QUERY_KEYS = frozenset({"q", "s", "search", "query"})
SKIP_INTERNAL_SEGMENTS = NON_CONTENT_SEGMENTS | NEWS_SEGMENTS | SHOP_SEGMENTS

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

# Exact general services plus shared infrastructure: a thematic *subdomain*
# is preserved if its parent is not shared, never collapsed to an eTLD+1.
SHARED_SUFFIXES = frozenset({
    "github.com", "github.io", "gitlab.com", "reddit.com", "facebook.com",
    "instagram.com", "twitter.com", "x.com", "amazon.com", "amazonaws.com",
    "google.com", "googleapis.com", "googleusercontent.com", "youtube.com",
    "tiktok.com", "discord.com", "telegram.org", "cloudfront.net",
    "cloudflare.com", "cloudflare.net", "workers.dev", "pages.dev",
    "vercel.app", "netlify.app", "azurewebsites.net", "herokuapp.com",
    "firebaseapp.com", "firebaseio.com", "githubusercontent.com",
    "jsdelivr.net", "npmjs.com", "microsoft.com", "apple.com",
    "paypal.com", "stripe.com", "wordpress.com", "blogspot.com",
    "wikipedia.org", "archive.org", "googlevideo.com", "akamaihd.net",
    "fastly.net", "githubassets.com", "localhost",
})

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


def normalize_hostname(value: object) -> str | None:
    """Normalize an explicit HTTPS/HTTP site URL or bare hostname, never paths."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    value = value.strip()
    if any(char.isspace() for char in value) or value.startswith(("//", "*", "!")):
        return None
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return None
        if parsed.port is not None and parsed.port not in (80, 443):
            return None
        raw = parsed.hostname
        if not raw or raw.endswith(".."):
            return None
        host = raw.rstrip(".").encode("idna").decode("ascii").lower()
        if len(host) > 253 or not utils.is_valid_domain(host) or "." not in host:
            return None
        if host.endswith((".local", ".localhost", ".invalid", ".test", ".example", ".internal")):
            return None
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            return host
    except (ValueError, UnicodeError):
        return None


def is_shared(host: str) -> bool:
    return any(host == suffix or host.endswith("." + suffix) for suffix in SHARED_SUFFIXES)


def safe_hostname(host: str) -> bool:
    """Exclude known infrastructure without converting a child to its parent."""
    return normalize_hostname(host) == host and not is_shared(host)


def normalize_languages(value: object) -> tuple[str, ...]:
    raw: list[object] = cast(list[object], value) if isinstance(value, list) else [value]
    languages: set[str] = set()
    aliases = {
        "english": "en", "italiano": "it", "japanese": "ja", "korean": "ko",
        "chinese": "zh", "indonesian": "id", "vietnamese": "vi",
        "thai": "th", "spanish": "es", "portuguese": "pt",
        "french": "fr", "german": "de", "russian": "ru",
        "turkish": "tr", "arabic": "ar", "العربية": "ar",
    }
    for item in raw:
        if not isinstance(item, str):
            continue
        normalized = item.strip().replace("\u200e", "").lower().replace("_", "-").split("-", 1)[0]
        normalized = aliases.get(normalized, normalized)
        if normalized in SUPPORTED_LANGUAGES:
            languages.add(normalized)
    return tuple(sorted(languages))


def site_categories(text: str) -> tuple[str, ...]:
    """Infer only explicitly mentioned content categories from page metadata."""
    return tuple(name for name, pattern in CATEGORY_PATTERNS if pattern.search(text))


def content_page_path(path: str) -> bool:
    """Concrete content route (not merely a /manga section landing page)."""
    return bool(CONTENT_PAGE_PATH.search(unquote(path)))


def has_topical_hostname_hint(host: str) -> bool:
    """Heuristic priority hint for unverified domain lists, never verification."""
    return bool(_TOPICAL_HOST_HINT.search(host)) and not bool(_FALSE_HOST_SUBSTRING.search(host))
