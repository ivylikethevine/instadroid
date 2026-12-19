"""FreshRSS's INTERNAL_HOST_ALLOWLIST entry for the feed server's address, which /subscribe shows."""

from ipaddress import ip_address
from urllib.parse import SplitResult, urlsplit


def allow_entry(base: str) -> str | None:
    """`base` as an entry of FreshRSS's INTERNAL_HOST_ALLOWLIST (`host:port`, the scheme's port when the
    URL names none), or None for a public IP address, which FreshRSS fetches without one. A hostname
    gets an entry: only FreshRSS knows what it resolves to there."""
    parts: SplitResult = urlsplit(base)
    host: str = parts.hostname or ""
    try:
        if ip_address(host).is_global:
            return None
    except ValueError:
        pass
    port: int = parts.port or (443 if parts.scheme == "https" else 80)
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
