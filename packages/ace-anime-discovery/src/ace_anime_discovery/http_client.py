"""Pinned-DNS HTTPS client, URL normalization and bounded request budget.

All crawler traffic is HTTPS to DNS-validated global addresses without
automatic redirects, authentication or proxy bypass.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from ace_anime_discovery.taxonomy import normalize_hostname

AGENT = "ace-hosts-discovery/1.0"
MAX_HTML = 650_000
MAX_ROBOTS = 100_000


def normalize_url(raw: str) -> str | None:
    """Validate untrusted URLs, including Unicode IDNs and percent-encoded paths."""
    if not raw or len(raw) > 2048 or any(ord(ch) < 32 for ch in raw):
        return None
    try:
        value = urlsplit(raw.strip())
        if (value.scheme != "https" or value.username or value.password
                or value.port not in (None, 443)):
            return None
        host = normalize_hostname(raw)
        if host is None:
            return None
        path = quote(unquote(value.path or "/"), safe="/:@!$&'()*+,;=-._~%")
        # Strip common tracking parameters to collapse duplicate crawl URLs.
        query_text = "&".join(
            p for p in value.query.split("&")
            if p and not p.lower().startswith(("utm_", "fbclid=", "gclid="))
        )[:240]
        query = quote(query_text, safe=":/?&=;+%@!$'()*,-._~")[:720]
        # Never publish an incomplete percent escape after the byte cap.
        last_escape = query.rfind("%")
        if last_escape >= len(query) - 2:
            query = query[:last_escape]
        return urlunsplit(("https", host, path, query, ""))
    except (ValueError, UnicodeError):
        return None


def resolved_public_addresses(host: str) -> tuple[str, ...]:
    """Reject an entire DNS answer set if even one address is non-global."""
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = tuple(sorted({str(item[4][0]) for item in answers}))
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise ValueError("DNS resolved to a non-public address")
    return ips


def is_public_dns(host: str) -> bool:
    """Require all currently resolved addresses to be globally routable."""
    try:
        return bool(resolved_public_addresses(host))
    except (OSError, ValueError):
        return False


@dataclass(frozen=True)
class PageResponse:
    status: int
    content_type: str
    body: bytes
    location: str = ""


class RequestBudget:
    def __init__(self, max_requests: int, max_seconds: float) -> None:
        self.limit: int = max_requests
        self.deadline: float = time.monotonic() + max_seconds
        self.requests: int = 0
        self._lock: threading.Lock = threading.Lock()

    def consume(self) -> bool:
        with self._lock:
            if self.requests >= self.limit or time.monotonic() >= self.deadline:
                return False
            self.requests += 1
            return True

    def remaining(self) -> bool:
        with self._lock:
            return self.requests < self.limit and time.monotonic() < self.deadline


def safe_get(
    url: str,
    budget: RequestBudget,
    *,
    timeout: float = 5,
    max_bytes: int = MAX_HTML,
    headers: dict[str, str] | None = None,
) -> PageResponse:
    """HTTPS with pinned public IP, SNI/certificate for original host, no redirects.

    http.client's connection factory receives an already-vetted IP; it cannot
    perform a second DNS lookup that rebounds to private infrastructure.
    """
    normalized = normalize_url(url)
    if normalized is None:
        raise ValueError("invalid or unsafe HTTPS URL")
    parts = urlsplit(normalized)
    host = parts.hostname
    if host is None:
        raise ValueError("missing hostname")
    addresses = resolved_public_addresses(host)
    if not budget.consume():
        raise RuntimeError("request or duration budget exhausted")
    # HTTPSConnection still uses 'host' for SNI and certificate verification.
    connection = http.client.HTTPSConnection(
        host, timeout=timeout, context=ssl.create_default_context()
    )
    ip = addresses[0]

    def pinned_socket(
        _address: tuple[str, int],
        timeout: float | None = None,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        return socket.create_connection(
            (ip, 443), timeout=timeout, source_address=source_address
        )

    setattr(connection, "_create_connection", pinned_socket)
    try:
        target = parts.path + (("?" + parts.query) if parts.query else "")
        request_headers = {
            "User-Agent": AGENT,
            "Accept": "text/html,application/xml;q=0.9,*/*;q=0.1",
        }
        if headers:
            request_headers.update(headers)
        connection.request("GET", target, headers=request_headers)
        response = connection.getresponse()
        if int(response.headers.get("content-length", "0") or "0") > max_bytes:
            raise ValueError("response declared too large")
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("response exceeded byte limit")
        return PageResponse(
            response.status,
            response.headers.get("content-type", ""),
            data,
            response.headers.get("location", "")[:2048],
        )
    finally:
        connection.close()
