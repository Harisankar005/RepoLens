"""Outbound DNS and IP validation to prevent SSRF and DNS rebinding attacks."""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

from repolens_api.core.exceptions import ValidationError

_ALLOWED_HOSTS = frozenset({"github.com", "www.github.com"})
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")


class SsrfBlockedError(ValidationError):
    """Raised when a hostname or resolved IP violates outbound SSRF policy."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="ssrf_blocked")


@dataclass(frozen=True, slots=True)
class VerifiedDestination:
    """Verified public network target returned by DNS resolution check."""

    hostname: str
    resolved_ips: tuple[str, ...]


def is_public_ip(addr: str) -> bool:
    """Return True only if the address is a globally routable public IP."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_WELL_KNOWN_NET:
            # Unwrap RFC 6052 NAT64-synthesized IPv6 and validate the underlying IPv4 target.
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)

    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def verify_public_github_destination(clone_url: str) -> VerifiedDestination:
    """Validate URL host and verify all DNS-resolved IPs are public, non-reserved addresses."""
    parsed = urlparse(clone_url)
    if parsed.scheme.lower() != "https":
        raise SsrfBlockedError("Only HTTPS outbound clone targets are allowed.")

    hostname = (parsed.hostname or "").lower()
    if hostname not in _ALLOWED_HOSTS:
        raise SsrfBlockedError(f"Host '{hostname}' is outside the allowed GitHub host allowlist.")

    try:
        addr_info = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SsrfBlockedError(
            f"DNS resolution failed for '{hostname}' ({type(exc).__name__})."
        ) from exc

    ips: list[str] = []
    for entry in addr_info:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if not is_public_ip(ip_str):
            raise SsrfBlockedError(
                f"Resolved destination IP '{ip_str}' for '{hostname}' is not a public routable IP."
            )
        if ip_str not in ips:
            ips.append(ip_str)

    if not ips:
        raise SsrfBlockedError(f"No valid public IP addresses resolved for '{hostname}'.")

    return VerifiedDestination(hostname=hostname, resolved_ips=tuple(ips))
