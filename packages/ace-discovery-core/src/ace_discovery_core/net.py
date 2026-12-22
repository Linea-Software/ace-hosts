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
import zlib
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from ace_discovery_core.domain import normalize_hostname

AGENT = "ace-hosts-discovery/1.0"
MAX_HTML = 650_000
MAX_ROBOTS = 100_000
_READ_CHUNK_BYTES = 16_384
_DEFAULT_DNS_TTL = 300.0
_MAX_DNS_CACHE = 4096
_MAX_IDLE_CONNECTIONS = 64

_SSL_CONTEXT_LOCK = threading.Lock()
_ssl_context_cache: list[ssl.SSLContext] = []


def shared_ssl_context() -> ssl.SSLContext:
    """Return a lazily initialized, reusable default TLS context."""
    with _SSL_CONTEXT_LOCK:
        if not _ssl_context_cache:
            _ssl_context_cache.append(ssl.create_default_context())
        return _ssl_context_cache[0]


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
        query_text = "&".join(
            p for p in value.query.split("&")
            if p and not p.lower().startswith(("utm_", "fbclid=", "gclid="))
        )[:240]
        query = quote(query_text, safe=":/?&=;+%@!$'()*,-._~")[:720]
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


class _ReadableResponse(Protocol):
    def read(self, amt: int = -1) -> bytes: ...


def _parse_content_length(raw: str) -> int:
    text = raw.strip()
    return int(text) if text.isdigit() else 0


def _read_response_body(
    response: _ReadableResponse,
    *,
    content_type: str,
    content_encoding: str,
    content_length: str,
    max_bytes: int,
    truncate: bool,
) -> tuple[bytes, bool]:
    """Read response body with bounded gzip decompression and optional HTML truncation.

    Returns ``(body, was_truncated)``. Callers must close keep-alive connections
    when ``was_truncated`` is True so unread bytes never bleed into subsequent requests.
    """
    is_gzip = content_encoding.lower().strip() in ("gzip", "x-gzip")
    allow_truncate = truncate and "html" in content_type.lower()
    declared = _parse_content_length(content_length)
    if declared > max_bytes and not allow_truncate:
        raise ValueError("response declared too large")

    if not is_gzip:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            if allow_truncate:
                return data[:max_bytes], True
            raise ValueError("response exceeded byte limit")
        return data, False

    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    wire_read = 0
    wire_limit = max_bytes if allow_truncate else max_bytes + 1
    try:
        while True:
            to_read = min(_READ_CHUNK_BYTES, wire_limit - wire_read)
            if to_read <= 0:
                if allow_truncate:
                    return bytes(out), True
                raise ValueError("response exceeded byte limit")
            chunk = response.read(to_read)
            if not chunk:
                break
            wire_read += len(chunk)
            pending = chunk
            while pending:
                remaining = max_bytes - len(out)
                if remaining <= 0:
                    if allow_truncate:
                        return bytes(out), True
                    raise ValueError("response exceeded byte limit")
                piece = decompressor.decompress(pending, max_length=remaining + 1)
                if len(out) + len(piece) > max_bytes:
                    if allow_truncate:
                        out.extend(piece[:remaining])
                        return bytes(out), True
                    raise ValueError("response exceeded byte limit")
                out.extend(piece)
                pending = decompressor.unconsumed_tail
        tail = decompressor.flush()
        if tail:
            remaining = max_bytes - len(out)
            if len(tail) > remaining:
                if allow_truncate:
                    out.extend(tail[:remaining])
                    return bytes(out), True
                raise ValueError("response exceeded byte limit")
            out.extend(tail)
    except zlib.error as error:
        raise ValueError("invalid gzip response") from error
    return bytes(out), False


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


def _new_pinned_connection(
    host: str,
    ip: str,
    timeout: float,
    context: ssl.SSLContext,
) -> http.client.HTTPSConnection:
    connection = http.client.HTTPSConnection(host, timeout=timeout, context=context)

    def pinned_socket(
        _address: tuple[str, int],
        timeout: float | None = None,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        return socket.create_connection(
            (ip, 443), timeout=timeout, source_address=source_address
        )

    setattr(connection, "_create_connection", pinned_socket)
    return connection


class PinnedHttpClient:
    """Reusable pinned-DNS HTTPS client with TTL DNS cache and keep-alive pool."""

    def __init__(
        self,
        *,
        dns_ttl: float = _DEFAULT_DNS_TTL,
        max_dns_cache: int = _MAX_DNS_CACHE,
        max_idle_connections: int = _MAX_IDLE_CONNECTIONS,
        resolver: Callable[[str], tuple[str, ...]] = resolved_public_addresses,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._dns_ttl: float = dns_ttl
        self._max_dns_cache: int = max_dns_cache
        self._max_idle: int = max_idle_connections
        self._resolver: Callable[[str], tuple[str, ...]] = resolver
        self._ssl_context: ssl.SSLContext = ssl_context or shared_ssl_context()
        self._dns_lock: threading.Lock = threading.Lock()
        self._dns_cache: OrderedDict[str, tuple[float, tuple[str, ...]]] = OrderedDict()
        self._pool_lock: threading.Lock = threading.Lock()
        self._pool: OrderedDict[tuple[str, str], list[http.client.HTTPSConnection]] = OrderedDict()
        self._idle_count: int = 0

    def resolve(self, host: str) -> tuple[str, ...]:
        now = time.monotonic()
        if self._dns_ttl > 0 and self._max_dns_cache > 0:
            with self._dns_lock:
                cached = self._dns_cache.get(host)
                if cached is not None and cached[0] > now:
                    self._dns_cache.move_to_end(host)
                    return cached[1]
        ips = self._resolver(host)
        if self._dns_ttl > 0 and self._max_dns_cache > 0:
            with self._dns_lock:
                self._dns_cache[host] = (now + self._dns_ttl, ips)
                self._dns_cache.move_to_end(host)
                while len(self._dns_cache) > self._max_dns_cache:
                    self._dns_cache.popitem(last=False)
        return ips

    def _checkout(self, host: str, ip: str, timeout: float) -> tuple[http.client.HTTPSConnection, bool]:
        key = (host, ip)
        with self._pool_lock:
            bucket = self._pool.get(key)
            if bucket:
                conn = bucket.pop()
                self._idle_count -= 1
                if not bucket:
                    del self._pool[key]
                conn.timeout = timeout
                return conn, True
        return _new_pinned_connection(host, ip, timeout, self._ssl_context), False

    def _checkin(self, host: str, ip: str, conn: http.client.HTTPSConnection) -> None:
        if self._max_idle <= 0:
            conn.close()
            return
        evicted: http.client.HTTPSConnection | None = None
        key = (host, ip)
        with self._pool_lock:
            bucket = self._pool.setdefault(key, [])
            bucket.append(conn)
            self._pool.move_to_end(key)
            self._idle_count += 1
            if self._idle_count > self._max_idle:
                oldest_key, oldest_bucket = next(iter(self._pool.items()))
                evicted = oldest_bucket.pop(0)
                self._idle_count -= 1
                if not oldest_bucket:
                    del self._pool[oldest_key]
        if evicted is not None:
            evicted.close()

    def close(self) -> None:
        connections: list[http.client.HTTPSConnection] = []
        with self._pool_lock:
            for bucket in self._pool.values():
                connections.extend(bucket)
            self._pool.clear()
            self._idle_count = 0
        for conn in connections:
            try:
                conn.close()
            except OSError:
                pass

    def get(
        self,
        url: str,
        budget: RequestBudget,
        *,
        timeout: float = 5,
        max_bytes: int = MAX_HTML,
        headers: dict[str, str] | None = None,
        truncate: bool = False,
    ) -> PageResponse:
        normalized = normalize_url(url)
        if normalized is None:
            raise ValueError("invalid or unsafe HTTPS URL")
        parts = urlsplit(normalized)
        host = parts.hostname
        if host is None:
            raise ValueError("missing hostname")
        ip = self.resolve(host)[0]
        if not budget.consume():
            raise RuntimeError("request or duration budget exhausted")
        target = parts.path + (("?" + parts.query) if parts.query else "")
        request_headers = {
            "User-Agent": AGENT,
            "Accept": "text/html,application/xml;q=0.9,*/*;q=0.1",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        if headers:
            request_headers.update(headers)
        for attempt in range(2):
            conn, reused = self._checkout(host, ip, timeout)
            keep_alive = False
            try:
                conn.request("GET", target, headers=request_headers)
                response = conn.getresponse()
                data, truncated = _read_response_body(
                    response,
                    content_type=response.headers.get("content-type", ""),
                    content_encoding=response.headers.get("content-encoding", ""),
                    content_length=response.headers.get("content-length", ""),
                    max_bytes=max_bytes,
                    truncate=truncate,
                )
                conn_header = response.headers.get("connection", "").lower()
                keep_alive = (
                    not truncated
                    and response.version == 11
                    and not response.will_close
                    and "close" not in conn_header
                )
                return PageResponse(
                    response.status,
                    response.headers.get("content-type", ""),
                    data,
                    response.headers.get("location", "")[:2048],
                )
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                conn.close()
                if reused and attempt == 0:
                    continue
                raise
            finally:
                if keep_alive:
                    self._checkin(host, ip, conn)
                else:
                    conn.close()
        raise RuntimeError("keep-alive retry exhausted")


def safe_get(
    url: str,
    budget: RequestBudget,
    *,
    timeout: float = 5,
    max_bytes: int = MAX_HTML,
    headers: dict[str, str] | None = None,
    truncate: bool = False,
) -> PageResponse:
    """HTTPS with pinned public IP, SNI/certificate for original host, no redirects."""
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
    connection = _new_pinned_connection(host, addresses[0], timeout, shared_ssl_context())
    try:
        target = parts.path + (("?" + parts.query) if parts.query else "")
        request_headers = {
            "User-Agent": AGENT,
            "Accept": "text/html,application/xml;q=0.9,*/*;q=0.1",
            "Accept-Encoding": "gzip",
        }
        if headers:
            request_headers.update(headers)
        connection.request("GET", target, headers=request_headers)
        response = connection.getresponse()
        data, _truncated = _read_response_body(
            response,
            content_type=response.headers.get("content-type", ""),
            content_encoding=response.headers.get("content-encoding", ""),
            content_length=response.headers.get("content-length", ""),
            max_bytes=max_bytes,
            truncate=truncate,
        )
        return PageResponse(
            response.status,
            response.headers.get("content-type", ""),
            data,
            response.headers.get("location", "")[:2048],
        )
    finally:
        connection.close()
