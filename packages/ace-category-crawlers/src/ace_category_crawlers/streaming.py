"""Streaming / video / audio entertainment site verifier and profile."""
from __future__ import annotations

import re

from ace_discovery_core.domain import NEWS_SEGMENTS, NON_CONTENT_SEGMENTS, SHOP_SEGMENTS
from ace_discovery_core.html_helpers import (
    ERROR_TITLE_RE,
    ParsedHtml,
    strip_locale_segment,
    tag_markers,
)
from ace_discovery_core.profile import CategoryProfile, VerificationResult

_TOPIC_RE = re.compile(
    r"(?<![a-z])(?:streaming|stream\s+online|watch\s+movies?|watch\s+tv|"
    + r"watch\s+online|live\s+tv|live\s+stream|web\s+series|tv\s+shows?|"
    + r"movies?\s+online|films?\s+online|series\s+online|music\s+streaming|"
    + r"podcasts?|iptv|vod|ott)(?![a-z])|"
    + r"streaming\s+(?:film|serie|gratis)|pel[ií]culas?\s+online|"
    + r"assistir\s+filmes?|regarder\s+films?|filme\s+streamen|"
    + r"смотреть\s+фильмы|nonton\s+film|xem\s+phim|film\s+izle",
    re.IGNORECASE,
)
_CONTENT_PATH_RE = re.compile(
    r"^/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?"
    + r"(?:watch|movie|movies|film|films|show|shows|series|tv|episode|episodes|"
    + r"stream|live|channel|channels|video|videos|music|album|track|podcast|podcasts)/[^/?#]+",
    re.IGNORECASE,
)
_PLAYER_RE = re.compile(
    r"(?<![a-z])(?:video[-_\s]?player|media[-_\s]?player|stream[-_\s]?player|"
    + r"jwplayer|video-js|plyr|hls[-_\s]?player|audio[-_\s]?player|artplayer)(?![a-z])",
    re.IGNORECASE,
)
_EDITORIAL_TITLE_RE = re.compile(
    r"(?<![a-z])(?:reviews?|recap|box\s+office|news|interviews?|press\s+release|"
    + r"how\s+to|top\s+\d+|best\s+of|release\s+date)(?![a-z])",
    re.IGNORECASE,
)
_STREAM_SCHEMA = frozenset({
    "videoobject", "movie", "tvseries", "tvepisode", "tvseason",
    "broadcastservice", "musicrecording", "musicalbum", "podcastseries",
})
_CONTENT_SEGMENTS = frozenset({
    "watch", "movie", "movies", "film", "films", "show", "shows", "series",
    "tv", "episode", "episodes", "stream", "live", "channel", "music",
    "album", "podcast",
})


class StreamingVerifier:
    """Verify public video/audio streaming platforms while vetoing news/shops."""

    def verify_homepage(self, parsed: ParsedHtml, page_url: str) -> VerificationResult:
        del page_url
        if not parsed.title or ERROR_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "missing_or_error_title", parsed.title, (), ("error_title",))
        if _EDITORIAL_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "editorial_title", parsed.title, (), ("editorial_title",))
        if not _TOPIC_RE.search(parsed.prominent_text):
            return VerificationResult(False, "no_streaming_topic", parsed.title, (), ("no_topic",))
        signals: list[str] = ["homepage_streaming_topic"]
        if parsed.schema_types & _STREAM_SCHEMA:
            signals.append("streaming_schema")
        return VerificationResult(True, "verified_streaming_homepage", parsed.title, tuple(signals))

    def verify_content_page(
        self,
        parsed: ParsedHtml,
        page_url: str,
        *,
        homepage_verified: bool = False,
    ) -> VerificationResult:
        from urllib.parse import urlsplit

        segments = strip_locale_segment(urlsplit(page_url).path)
        if not segments:
            return VerificationResult(False, "homepage_route", parsed.title, (), ("homepage_route",))
        if any(seg in NON_CONTENT_SEGMENTS for seg in segments):
            return VerificationResult(False, "listing_route", parsed.title, (), ("listing_route",))
        if any(seg in NEWS_SEGMENTS for seg in segments) or parsed.schema_types & {"newsarticle", "blogposting"}:
            return VerificationResult(False, "editorial_page", parsed.title, (), ("editorial_page",))
        if any(seg in SHOP_SEGMENTS for seg in segments) or parsed.schema_types & {"product", "offer"}:
            return VerificationResult(False, "commerce_page", parsed.title, (), ("commerce_page",))
        if not parsed.title or ERROR_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "missing_or_error_title", parsed.title, (), ("error_title",))
        if _EDITORIAL_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "editorial_title", parsed.title, (), ("editorial_title",))

        has_topic = homepage_verified or bool(_TOPIC_RE.search(parsed.prominent_text))
        if not has_topic:
            return VerificationResult(False, "no_streaming_topic", parsed.title, (), ("no_topic",))

        soup = parsed.soup
        has_media = any(
            tag.get("src") or tag.has_attr("controls") or tag.get("data-src")
            for tag in soup.select("video, audio")
        )
        has_iframe = any(
            (addr := str(tag.get("src") or tag.get("data-src") or ""))
            and not addr.startswith(("javascript:", "data:", "#"))
            and (
                tag.has_attr("allowfullscreen")
                or "player" in tag_markers(tag).casefold()
                or "embed" in addr.casefold()
            )
            for tag in soup.select("iframe")
        )
        has_player = any(
            _PLAYER_RE.search(tag_markers(tag)) or tag.has_attr("data-stream")
            for tag in soup.select("div, section, main")
        )
        has_schema = bool(parsed.schema_types & _STREAM_SCHEMA)
        has_route = segments[0] in _CONTENT_SEGMENTS and len(segments) >= 2

        signals: list[str] = []
        if has_media or has_iframe or has_player:
            signals.append("playable_media")
        if has_schema:
            signals.append("streaming_schema")
        if has_route:
            signals.append("streaming_route")

        if (has_media or has_iframe or has_player) and (has_route or has_schema or homepage_verified):
            return VerificationResult(True, "verified_streaming_page", parsed.title, tuple(signals))
        if has_schema and has_route:
            return VerificationResult(True, "verified_streaming_catalog_page", parsed.title, tuple(signals))
        return VerificationResult(False, "insufficient_streaming_evidence", parsed.title, tuple(signals))


STREAMING_PROFILE = CategoryProfile(
    category="streaming",
    display_name="Streaming",
    public_indexes=(
        "https://en.wikipedia.org/wiki/List_of_streaming_media_services",
        "https://en.wikipedia.org/wiki/List_of_music_streaming_services",
    ),
    topical_pattern=_TOPIC_RE,
    content_path_pattern=_CONTENT_PATH_RE,
    verifier=StreamingVerifier(),
    search_queries={
        "en": "watch movies tv shows live streaming platform",
        "it": "streaming film serie tv diretta online",
        "es": "ver peliculas series streaming en vivo",
        "fr": "regarder films series streaming en ligne",
        "de": "filme serien live stream plattform",
        "pt": "assistir filmes series streaming ao vivo",
    },
)
