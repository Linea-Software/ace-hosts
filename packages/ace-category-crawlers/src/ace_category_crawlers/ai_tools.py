"""AI chatbots and generative AI web-app verifier and profile."""
from __future__ import annotations

import re

from ace_discovery_core.domain import NEWS_SEGMENTS, NON_CONTENT_SEGMENTS, SHOP_SEGMENTS
from ace_discovery_core.html_helpers import (
    ERROR_TITLE_RE,
    ParsedHtml,
    strip_locale_segment,
)
from ace_discovery_core.profile import CategoryProfile, VerificationResult

_TOPIC_RE = re.compile(
    r"(?<![a-z])(?:ai\s+chat|chatbot|generative\s+ai|ai\s+assistant|"
    + r"ai\s+image\s+generator|ai\s+video\s+generator|ai\s+voice|ai\s+writer|"
    + r"ai\s+companion|ai\s+agent|text[- ]to[- ]image|text[- ]to[- ]video|"
    + r"text[- ]to[- ]speech|llm\s+playground|prompt\s+generator|"
    + r"large\s+language\s+model|ai\s+studio|ai\s+copilot|character\s+ai)(?![a-z])|"
    + r"intelligenza\s+artificiale\s+chat|ia\s+generativa|generador\s+de\s+ia|"
    + r"g[eé]n[eé]rateur\s+ia|ki[- ]chat|生成式\s*ai|ai\s*チャット|ai\s*챗봇",
    re.IGNORECASE,
)
_CONTENT_PATH_RE = re.compile(
    r"^/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?"
    + r"(?:chat|playground|generate|generator|studio|models?|app|create|workspace|"
    + r"agents?|assistant|image|video|voice|pricing|features|characters?)/[^/?#]+",
    re.IGNORECASE,
)
_PROMPT_HINT_RE = re.compile(
    r"(?<![a-z])(?:prompt|ask\s+anything|ask\s+ai|type\s+a\s+message|"
    + r"send\s+a\s+message|enter\s+your\s+prompt|describe\s+what\s+you\s+want|"
    + r"generate\s+(?:image|video|text|code|audio)|start\s+chatting)(?![a-z])",
    re.IGNORECASE,
)
_EDITORIAL_VETO_SEGMENTS = NEWS_SEGMENTS | frozenset({
    "docs", "documentation", "paper", "papers", "research", "arxiv",
    "tutorial", "tutorials", "guide", "guides", "wiki", "glossary",
})
_EDITORIAL_TITLE_RE = re.compile(
    r"(?<![a-z])(?:news|review|benchmark|tutorial|how\s+to|research\s+paper|"
    + r"what\s+is|explained|top\s+\d+\s+ai|comparison|roundup|versus|\bvs\b)(?![a-z])",
    re.IGNORECASE,
)
_APP_SCHEMA = frozenset({"softwareapplication", "webapplication"})
_APP_SEGMENTS = frozenset({
    "chat", "playground", "generate", "generator", "studio", "models", "model",
    "app", "create", "workspace", "agent", "agents", "assistant", "image",
    "video", "voice", "pricing", "features", "character", "characters",
})


class AiToolsVerifier:
    """Verify interactive AI web apps while vetoing news, docs and research."""

    def verify_homepage(self, parsed: ParsedHtml, page_url: str) -> VerificationResult:
        del page_url
        if not parsed.title or ERROR_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "missing_or_error_title", parsed.title, (), ("error_title",))
        if _EDITORIAL_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "editorial_title", parsed.title, (), ("editorial_title",))
        if parsed.schema_types & {"newsarticle", "blogposting", "scholarlyarticle"}:
            return VerificationResult(False, "editorial_schema", parsed.title, (), ("editorial_schema",))
        if not _TOPIC_RE.search(parsed.prominent_text):
            return VerificationResult(False, "no_ai_tool_topic", parsed.title, (), ("no_topic",))
        signals: list[str] = ["homepage_ai_tool_topic"]
        if parsed.schema_types & _APP_SCHEMA:
            signals.append("app_schema")
        if self._has_prompt_ui(parsed):
            signals.append("interactive_prompt_ui")
        return VerificationResult(True, "verified_ai_tool_homepage", parsed.title, tuple(signals))

    @staticmethod
    def _has_prompt_ui(parsed: ParsedHtml) -> bool:
        for control in parsed.soup.select("textarea, input[type='text'], input:not([type]), [contenteditable='true']"):
            hint = " ".join((
                str(control.get("placeholder") or ""),
                str(control.get("aria-label") or ""),
                str(control.get("name") or ""),
            ))
            if _PROMPT_HINT_RE.search(hint):
                return True
        for button in parsed.soup.select("button, a"):
            label = button.get_text(" ", strip=True)[:80]
            if _PROMPT_HINT_RE.search(label):
                return True
        return False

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
        if any(seg in _EDITORIAL_VETO_SEGMENTS for seg in segments) or parsed.schema_types & {
            "newsarticle", "blogposting", "scholarlyarticle", "techarticle",
        }:
            return VerificationResult(False, "editorial_or_docs_page", parsed.title, (), ("editorial_page",))
        if any(seg in SHOP_SEGMENTS for seg in segments):
            return VerificationResult(False, "commerce_page", parsed.title, (), ("commerce_page",))
        if not parsed.title or ERROR_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "missing_or_error_title", parsed.title, (), ("error_title",))
        if _EDITORIAL_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "editorial_title", parsed.title, (), ("editorial_title",))

        has_topic = homepage_verified or bool(_TOPIC_RE.search(parsed.prominent_text))
        if not has_topic:
            return VerificationResult(False, "no_ai_tool_topic", parsed.title, (), ("no_topic",))

        has_ui = self._has_prompt_ui(parsed)
        has_schema = bool(parsed.schema_types & _APP_SCHEMA)
        has_route = segments[0] in _APP_SEGMENTS

        signals: list[str] = []
        if has_ui:
            signals.append("interactive_prompt_ui")
        if has_schema:
            signals.append("app_schema")
        if has_route:
            signals.append("ai_app_route")

        if has_ui and (has_route or has_schema or homepage_verified):
            return VerificationResult(True, "verified_ai_app_page", parsed.title, tuple(signals))
        if has_schema and has_route:
            return VerificationResult(True, "verified_ai_product_page", parsed.title, tuple(signals))
        return VerificationResult(False, "insufficient_ai_tool_evidence", parsed.title, tuple(signals))


AI_TOOLS_PROFILE = CategoryProfile(
    category="ai-tools",
    display_name="AI Tools",
    public_indexes=(
        "https://en.wikipedia.org/wiki/List_of_chatbots",
        "https://en.wikipedia.org/wiki/Generative_artificial_intelligence",
    ),
    topical_pattern=_TOPIC_RE,
    content_path_pattern=_CONTENT_PATH_RE,
    verifier=AiToolsVerifier(),
    search_queries={
        "en": "ai chatbot image generator playground web app",
        "it": "chat ia generatore immagini assistente ai online",
        "es": "chatbot ia generador de imagenes asistente online",
        "fr": "chatbot ia generateur image assistant en ligne",
        "de": "ki chatbot bildgenerator assistent web app",
        "ja": "ai チャット 画像生成 アシスタント ツール",
    },
)
