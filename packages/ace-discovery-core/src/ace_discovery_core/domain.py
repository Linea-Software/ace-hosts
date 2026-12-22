"""Canonical domain normalization, shared infrastructure rules and atomic I/O."""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

PROJECT_ROOT = Path(os.environ.get("ACE_HOSTS_ROOT", ".")).resolve()
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?)*$"
)
RESERVED_DOMAINS = frozenset({"localhost.localdomain", "localhost", "broadcasthost"})

SUPPORTED_LANGUAGES = frozenset({
    "en", "it", "ja", "ko", "zh", "id", "vi", "th", "es", "pt", "fr",
    "de", "ru", "tr", "ar",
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

_LANGUAGE_ALIASES: dict[str, str] = {
    "english": "en", "italiano": "it", "japanese": "ja", "korean": "ko",
    "chinese": "zh", "indonesian": "id", "vietnamese": "vi",
    "thai": "th", "spanish": "es", "portuguese": "pt",
    "french": "fr", "german": "de", "russian": "ru",
    "turkish": "tr", "arabic": "ar", "العربية": "ar",
}


def is_valid_domain(domain: str) -> bool:
    return "." in domain and bool(_DOMAIN_RE.fullmatch(domain))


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
        if len(host) > 253 or not is_valid_domain(host) or "." not in host:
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
    for item in raw:
        if not isinstance(item, str):
            continue
        normalized = item.strip().replace("\u200e", "").lower().replace("_", "-").split("-", 1)[0]
        normalized = _LANGUAGE_ALIASES.get(normalized, normalized)
        if normalized in SUPPORTED_LANGUAGES:
            languages.add(normalized)
    return tuple(sorted(languages))


def iter_domains(path: Path) -> Iterator[str]:
    """Read ordinary domain lists, hosts entries and Adblock domain rules."""
    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("||"):
                line = line[2:].split("^", 1)[0]
            line = re.sub(r"^[a-z][a-z0-9+.-]*://", "", line, flags=re.I)
            line = line.split("/", 1)[0].lstrip("*.")
            for token in line.split():
                domain = token.strip(".,;").lower().rstrip(".")
                if domain in RESERVED_DOMAINS or not is_valid_domain(domain):
                    continue
                try:
                    ipaddress.ip_address(domain)
                except ValueError:
                    yield domain


def atomic_write_lines(path: Path, lines: Iterable[str]) -> None:
    """Write complete output to a sibling temporary file, then replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write(line)
                handle.write("\n")
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def setup_logging(level: str = "INFO") -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=getattr(logging, level.upper(), logging.INFO),
            format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        )
