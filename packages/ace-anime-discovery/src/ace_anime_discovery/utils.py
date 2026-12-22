"""Compatibility re-exports from ace_discovery_core.domain."""
from __future__ import annotations

from ace_discovery_core.domain import (
    PROJECT_ROOT,
    atomic_write_lines,
    is_valid_domain,
    iter_domains,
    setup_logging,
)

__all__ = [
    "PROJECT_ROOT",
    "atomic_write_lines",
    "is_valid_domain",
    "iter_domains",
    "setup_logging",
]
