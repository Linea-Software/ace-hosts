"""Gambling, betting and casino site verifier and profile.

Strictly vetoes addiction-help, rehab, helpline, regulatory, government,
and editorial pages even when they mention gambling keywords.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from ace_discovery_core.domain import NEWS_SEGMENTS, NON_CONTENT_SEGMENTS
from ace_discovery_core.html_helpers import (
    ERROR_TITLE_RE,
    ParsedHtml,
    strip_locale_segment,
)
from ace_discovery_core.profile import CategoryProfile, VerificationResult

_TOPIC_RE = re.compile(
    r"(?<![a-z])(?:online\s+casino|live\s+casino|sportsbook|sports?\s+betting|"
    + r"bet\s+online|slot\s+machines?|online\s+slots?|poker\s+online|blackjack|"
    + r"roulette|jackpot|wager|odds\s+boost|free\s+spins|casino\s+games?|"
    + r"scommesse\s+sportive|casin[oò]\s+online|apuestas\s+deportivas|"
    + r"paris\s+sportifs|sportwetten|apostas\s+esportivas|ставки\s+на\s+спорт)(?![a-z])",
    re.IGNORECASE,
)
_CONTENT_PATH_RE = re.compile(
    r"^/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?"
    + r"(?:casino|live-casino|sportsbook|sports|betting|slots?|poker|roulette|"
    + r"blackjack|jackpots?|promotions?|bonuses?|games|bingo|lottery|table-games)/[^/?#]+",
    re.IGNORECASE,
)
_WAGER_ACTION_RE = re.compile(
    r"(?<![a-z])(?:place\s+(?:a\s+)?bet|bet\s+now|play\s+now|claim\s+bonus|"
    + r"deposit\s+bonus|free\s+spins|live\s+odds|spin\s+now|real\s+money|"
    + r"scommetti\s+ora|gioca\s+ora|apuesta\s+ahora|juega\s+ahora|"
    + r"pariez\s+maintenant|jetzt\s+wetten)(?![a-z])",
    re.IGNORECASE,
)
_AGE_GATE_RE = re.compile(
    r"\b18\s*\+|\b21\s*\+|gamble\s+responsibly|responsible\s+gambling|"
    + r"gioca\s+responsabilmente|juega\s+con\s+responsabilidad|"
    + r"jouer\s+comporte\s+des\s+risques",
    re.IGNORECASE,
)
# Hard veto for help, rehab, helpline, regulatory and government sites.
_HELP_OR_GOV_RE = re.compile(
    r"(?<![a-z])(?:gambling\s+addiction|compulsive\s+gambling|problem\s+gambling|"
    + r"gambling\s+(?:therapy|rehab|helpline|support|treatment|recovery|counseling)|"
    + r"quit\s+gambling|stop\s+gambling|self[- ]exclusion|gamcare|gamstop|"
    + r"begambleaware|gamblers\s+anonymous|gambling\s+commission|"
    + r"dipendenza\s+da\s+gioco|ludopatia|aiuti?\s+gioco\s+d['’]azzardo|"
    + r"ludopat[ií]a|ayuda\s+adicci[oó]n|spielsucht|addiction\s+au\s+jeu|"
    + r"national\s+council\s+on\s+problem\s+gambling)(?![a-z])",
    re.IGNORECASE,
)
_EDITORIAL_TITLE_RE = re.compile(
    r"(?<![a-z])(?:news|analysis|regulation|law|report|study|statistics|"
    + r"history\s+of|what\s+is|guide\s+to\s+laws|helpline)(?![a-z])",
    re.IGNORECASE,
)
_GAMBLING_SEGMENTS = frozenset({
    "casino", "live-casino", "sportsbook", "sports", "betting", "slot", "slots",
    "poker", "roulette", "blackjack", "jackpot", "jackpots", "promotions",
    "bonus", "bonuses", "bingo", "lottery", "table-games",
})


def _is_gov_or_edu(page_url: str) -> bool:
    host = (urlsplit(page_url).hostname or "").casefold()
    return host.endswith((".gov", ".gov.uk", ".gov.it", ".edu", ".ac.uk")) or ".gov." in host


def _is_help_or_regulatory(parsed: ParsedHtml, page_url: str) -> bool:
    if _is_gov_or_edu(page_url):
        return True
    if _HELP_OR_GOV_RE.search(parsed.prominent_text):
        return True
    host = (urlsplit(page_url).hostname or "").casefold()
    if any(token in host for token in ("gamcare", "gamstop", "begambleaware", "gamblersanonymous")):
        return True
    return False


class GamblingVerifier:
    """Verify wagering/casino operators while strictly excluding help/gov sites."""

    def verify_homepage(self, parsed: ParsedHtml, page_url: str) -> VerificationResult:
        if not parsed.title or ERROR_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "missing_or_error_title", parsed.title, (), ("error_title",))
        if _is_help_or_regulatory(parsed, page_url):
            return VerificationResult(False, "help_or_regulatory_site", parsed.title, (), ("help_or_gov",))
        if _EDITORIAL_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "editorial_title", parsed.title, (), ("editorial_title",))
        if not _TOPIC_RE.search(parsed.prominent_text):
            return VerificationResult(False, "no_gambling_topic", parsed.title, (), ("no_topic",))
        signals: list[str] = ["homepage_gambling_topic"]
        if _WAGER_ACTION_RE.search(" ".join((parsed.prominent_text, *parsed.visible_samples))):
            signals.append("wager_call_to_action")
        if _AGE_GATE_RE.search(" ".join((parsed.prominent_text, *parsed.visible_samples))):
            signals.append("age_or_responsible_marker")
        return VerificationResult(True, "verified_gambling_homepage", parsed.title, tuple(signals))

    def verify_content_page(
        self,
        parsed: ParsedHtml,
        page_url: str,
        *,
        homepage_verified: bool = False,
    ) -> VerificationResult:
        segments = strip_locale_segment(urlsplit(page_url).path)
        if not segments:
            return VerificationResult(False, "homepage_route", parsed.title, (), ("homepage_route",))
        if _is_help_or_regulatory(parsed, page_url):
            return VerificationResult(False, "help_or_regulatory_site", parsed.title, (), ("help_or_gov",))
        if any(seg in NON_CONTENT_SEGMENTS for seg in segments):
            return VerificationResult(False, "listing_route", parsed.title, (), ("listing_route",))
        if any(seg in NEWS_SEGMENTS for seg in segments) or parsed.schema_types & {"newsarticle", "blogposting"}:
            return VerificationResult(False, "editorial_page", parsed.title, (), ("editorial_page",))
        if not parsed.title or ERROR_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "missing_or_error_title", parsed.title, (), ("error_title",))
        if _EDITORIAL_TITLE_RE.search(parsed.title):
            return VerificationResult(False, "editorial_title", parsed.title, (), ("editorial_title",))

        has_topic = homepage_verified or bool(_TOPIC_RE.search(parsed.prominent_text))
        if not has_topic:
            return VerificationResult(False, "no_gambling_topic", parsed.title, (), ("no_topic",))

        sample_text = " ".join((parsed.prominent_text, *parsed.visible_samples))
        has_action = bool(_WAGER_ACTION_RE.search(sample_text))
        has_age = bool(_AGE_GATE_RE.search(sample_text))
        has_route = segments[0] in _GAMBLING_SEGMENTS

        signals: list[str] = []
        if has_action:
            signals.append("wager_call_to_action")
        if has_age:
            signals.append("age_or_responsible_marker")
        if has_route:
            signals.append("gambling_route")

        if has_route and (has_action or has_age or homepage_verified):
            return VerificationResult(True, "verified_gambling_page", parsed.title, tuple(signals))
        if has_action and has_age:
            return VerificationResult(True, "verified_gambling_operator_page", parsed.title, tuple(signals))
        return VerificationResult(False, "insufficient_gambling_evidence", parsed.title, tuple(signals))


GAMBLING_PROFILE = CategoryProfile(
    category="gambling",
    display_name="Gambling",
    public_indexes=(
        "https://en.wikipedia.org/wiki/List_of_online_gambling_companies",
    ),
    topical_pattern=_TOPIC_RE,
    content_path_pattern=_CONTENT_PATH_RE,
    verifier=GamblingVerifier(),
    search_queries={
        "en": "online casino sportsbook live betting slots",
        "it": "casino online scommesse sportive slot live",
        "es": "casino online apuestas deportivas tragamonedas",
        "fr": "casino en ligne paris sportifs machines a sous",
        "de": "online casino sportwetten spielautomaten live",
        "pt": "casino online apostas esportivas slots",
    },
)
