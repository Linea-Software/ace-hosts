"""Compatibility re-exports from ace_discovery_core.net."""
from __future__ import annotations

from ace_discovery_core.net import (
    AGENT,
    MAX_HTML,
    MAX_ROBOTS,
    PageResponse,
    PinnedHttpClient,
    RequestBudget,
    is_public_dns,
    normalize_url,
    resolved_public_addresses,
    safe_get,
    shared_ssl_context,
)

__all__ = [
    "AGENT",
    "MAX_HTML",
    "MAX_ROBOTS",
    "PageResponse",
    "PinnedHttpClient",
    "RequestBudget",
    "is_public_dns",
    "normalize_url",
    "resolved_public_addresses",
    "safe_get",
    "shared_ssl_context",
]
