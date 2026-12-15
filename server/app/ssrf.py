"""Outbound-URL safety for notification channels.

Notification URLs are user supplied and are fetched by the server, so by default
we refuse loopback / link-local / private targets (SSRF guard). Operators who run
Nextcloud, Bark or a webhook receiver on their LAN can set
``GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS=1``.

All DNS resolution goes through the event loop's executor: a blocking
``socket.getaddrinfo`` call here would stall the *entire* asyncio server (agent
WebSocket included) for the duration of the lookup.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Optional
from urllib.parse import urlsplit

ALLOWED_SCHEMES = ("http", "https")

# Upper bound for a DNS lookup; a hung resolver must not wedge the request.
DNS_TIMEOUT = 5.0


class UnsafeUrl(ValueError):
    pass


def _is_public_ip(ip: ipaddress._BaseAddress) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _split(url: str) -> tuple[str, str, Optional[int]]:
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise UnsafeUrl(f"invalid URL: {exc}") from None
    if parts.scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrl("only http/https URLs are allowed")
    host = parts.hostname
    if not host:
        raise UnsafeUrl("URL has no host")
    return parts.scheme, host, parts.port


async def _resolve(loop: asyncio.AbstractEventLoop, host: str, port: int):
    # getaddrinfo() resolves without blocking; the *lookup* itself runs in the
    # loop's default executor (anyio instruments the blocking socket module).
    return await loop.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)


async def ensure_safe_url_async(url: str, *, allow_private: bool = False) -> None:
    """Async twin of :func:`ensure_safe_url` (non-blocking DNS)."""
    _scheme, host, port = _split(url)
    if allow_private:
        return
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(_resolve(loop, host, port or 80), timeout=DNS_TIMEOUT)
    except (socket.gaierror, OSError, asyncio.TimeoutError):
        return  # unresolvable now; httpx will fail the request itself
    addrs = {info[4][0] for info in infos}
    for raw in addrs:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if not _is_public_ip(ip):
            raise UnsafeUrl(
                f"refusing to send notifications to private address {ip}; "
                "set GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS=1 to allow LAN targets"
            )


def ensure_safe_url(url: str, *, allow_private: bool = False) -> None:
    """Synchronous guard kept for callers/tests that are not on an event loop."""
    _scheme, host, port = _split(url)
    if allow_private:
        return
    try:
        addrs = {info[4][0] for info in socket.getaddrinfo(host, port or 80, proto=socket.IPPROTO_TCP)}
    except socket.gaierror:
        return  # unresolvable now; httpx will fail the request itself
    for raw in addrs:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if not _is_public_ip(ip):
            raise UnsafeUrl(
                f"refusing to send notifications to private address {ip}; "
                "set GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS=1 to allow LAN targets"
            )
