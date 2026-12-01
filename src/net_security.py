"""Network & URL security helpers (SSRF protection, safe URL validation).

Used whenever the server makes an outbound request to a URL that originated
from user input or admin configuration (Etsy image uploads, generic mail
webhooks, custom S3 endpoints, SMTP hosts) or validates URLs stored for display
in the UI.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse


# Schemes allowed for user-supplied links/images displayed in the browser.
SAFE_DISPLAY_SCHEMES = frozenset({"http", "https"})

# Schemes allowed for server-side outbound fetches.
SAFE_OUTBOUND_SCHEMES = frozenset({"https"})


def is_safe_display_url(url: str, *, allow_relative: bool = True) -> bool:
    """Return True if ``url`` is safe to store and render in ``href`` / ``src``.

    Rejects ``javascript:``, ``data:``, ``vbscript:``, protocol-relative
    ``//evil.com``, and control characters.
    """
    if not isinstance(url, str):
        return False
    s = url.strip()
    if not s or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return False
    if allow_relative and s.startswith("/") and not s.startswith("//"):
        return True
    parsed = urlparse(s)
    return parsed.scheme.lower() in SAFE_DISPLAY_SCHEMES and bool(parsed.netloc)


def _is_disallowed_ip(ip_str: str) -> bool:
    """Return True if an IP address is private, loopback, link-local, multicast,
    reserved, or unspecified (including AWS IMDS 169.254.169.254 and IPv6 ULA).
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:169.254.169.254) so they
    # are checked against IPv4 private/link-local rules too.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_outbound_url(
    url: str,
    *,
    allow_http: bool = False,
    allow_private: bool = False,
    allowed_hosts: tuple[str, ...] | None = None,
) -> str:
    """Validate an outbound URL against SSRF. Returns the normalized URL or
    raises ``ValueError``.

    Checks:
    1. No control characters or embedded credentials (`user:pass@host`).
    2. Allowed scheme (`https` by default; `http` only if `allow_http=True`).
    3. Optional explicit hostname allowlist (`allowed_hosts`).
    4. Resolves DNS and rejects any private, loopback, link-local (IMDS),
       multicast, reserved, or non-global IP unless `allow_private=True`.
    """
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    cleaned = url.strip()
    if not cleaned or any(ord(c) < 0x20 or ord(c) == 0x7F for c in cleaned):
        raise ValueError("URL contains invalid characters")

    parsed = urlparse(cleaned)
    schemes = {"https", "http"} if allow_http else SAFE_OUTBOUND_SCHEMES
    if parsed.scheme.lower() not in schemes:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL must include a hostname")

    if allowed_hosts is not None:
        normalized_allow = {h.strip().lower().rstrip(".") for h in allowed_hosts if h}
        if hostname not in normalized_allow:
            raise ValueError(f"Host {hostname!r} is not in the allowed host list")

    if not allow_private:
        if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local") or hostname.endswith(".internal"):
            raise ValueError(f"Host {hostname!r} is not publicly routable")

        # Direct IP literal check before DNS lookup
        try:
            ipaddress.ip_address(hostname)
            if _is_disallowed_ip(hostname):
                raise ValueError(f"IP address {hostname!r} is not publicly routable")
            return cleaned
        except ValueError as exc:
            if "not publicly routable" in str(exc):
                raise

        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve host {hostname!r}") from exc

        if not infos:
            raise ValueError(f"Host {hostname!r} resolved to no addresses")

        for _family, _type, _proto, _canon, sockaddr in infos:
            ip_str = sockaddr[0]
            if _is_disallowed_ip(ip_str):
                raise ValueError(
                    f"Host {hostname!r} resolves to non-public address {ip_str!r}"
                )

    return cleaned


def validate_outbound_host(host: str, port: int = 587, *, allow_private: bool = False) -> str:
    """Validate a raw hostname/IP (e.g. SMTP_HOST) against SSRF."""
    if not isinstance(host, str):
        raise ValueError("Host must be a string")
    hostname = host.strip().lower().rstrip(".")
    if not hostname or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in hostname):
        raise ValueError("Host contains invalid characters")
    if allow_private:
        return hostname
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise ValueError(f"Host {hostname!r} is not publicly routable")
    try:
        ipaddress.ip_address(hostname)
        if _is_disallowed_ip(hostname):
            raise ValueError(f"IP address {hostname!r} is not publicly routable")
        return hostname
    except ValueError as exc:
        if "not publicly routable" in str(exc):
            raise
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host {hostname!r}") from exc
    for _family, _type, _proto, _canon, sockaddr in infos:
        if _is_disallowed_ip(sockaddr[0]):
            raise ValueError(f"Host {hostname!r} resolves to non-public address {sockaddr[0]!r}")
    return hostname
