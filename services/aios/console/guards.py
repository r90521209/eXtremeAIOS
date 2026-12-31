"""Request guards: local peer, Host header, demo token (spec 5.6 "示範端點的保護", section 6)."""

from __future__ import annotations

import hmac
import ipaddress
import secrets

__all__ = ["ALLOWED_HOSTS", "host_allowed", "is_loopback", "new_token", "token_matches"]

ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})


def is_loopback(address: str) -> bool:
    """Whether ``address`` is a loopback address (IPv4-mapped IPv6 included); anything unparseable is not."""
    try:
        parsed = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(parsed, "ipv4_mapped", None)
    return bool((mapped or parsed).is_loopback)


def host_allowed(header: str | None) -> bool:
    """The Host header names the local machine (keeps DNS-rebinding pages out); the port is ignored."""
    if not header:
        return False
    name = header.strip().lower()
    if name.startswith("["):  # [::1]:8787 is not an allowed name either; only the two literal names are
        return False
    return name.rsplit(":", 1)[0] in ALLOWED_HOSTS if ":" in name else name in ALLOWED_HOSTS


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_matches(expected: str, given: str | None) -> bool:
    if not given:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), given.encode("utf-8"))
