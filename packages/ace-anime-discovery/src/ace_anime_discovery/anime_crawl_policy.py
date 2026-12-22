"""Compatibility re-exports from ace_discovery_core.policy."""
from __future__ import annotations

from ace_discovery_core.policy import (
    PRIVATE_FILE_SUFFIXES,
    PRIVATE_QUERY_KEYS,
    PRIVATE_SEGMENTS,
    SERVICE_HOST_PREFIXES,
    public_crawl_url,
)

__all__ = [
    "PRIVATE_FILE_SUFFIXES",
    "PRIVATE_QUERY_KEYS",
    "PRIVATE_SEGMENTS",
    "SERVICE_HOST_PREFIXES",
    "public_crawl_url",
]
