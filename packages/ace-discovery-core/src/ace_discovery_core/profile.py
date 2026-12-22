"""Contracts for category-specific discovery crawlers."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from ace_discovery_core.html_helpers import ParsedHtml


@dataclass(frozen=True)
class VerificationResult:
    """Normalized homepage or internal content-page decision."""

    verified: bool
    reason: str
    title: str
    positive_signals: tuple[str, ...] = ()
    negative_signals: tuple[str, ...] = ()


class SiteVerifier(Protocol):
    def verify_homepage(self, parsed: ParsedHtml, page_url: str) -> VerificationResult: ...

    def verify_content_page(
        self,
        parsed: ParsedHtml,
        page_url: str,
        *,
        homepage_verified: bool = False,
    ) -> VerificationResult: ...


@dataclass(frozen=True)
class CategoryProfile:
    """Declarative definition for one category discovery crawler."""

    category: str
    display_name: str
    public_indexes: tuple[str, ...]
    topical_pattern: re.Pattern[str]
    content_path_pattern: re.Pattern[str]
    verifier: SiteVerifier
    search_queries: dict[str, str]
    seed_filename: str | None = None
    exceptions_filename: str | None = None

    @property
    def resolved_seed_filename(self) -> str:
        return self.seed_filename or f"{self.category}.txt"

    @property
    def resolved_exceptions_filename(self) -> str:
        return self.exceptions_filename or f"{self.category}.txt"


@dataclass(frozen=True)
class CandidateRecord:
    hostname: str
    category: str
    review_eligible: bool
    homepage_verified: bool
    verified_pages: int
    distinct_titles: int
    reason: str
    evidence_urls: tuple[str, ...]
    signals: tuple[str, ...]
